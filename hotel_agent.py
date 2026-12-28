import atexit
import os
import sys
import time
import json
import re
import logging

import requests
from dotenv import load_dotenv

# ============================================================
# CONFIGURATION
# ============================================================

load_dotenv()

BASE = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
KEY = os.getenv("HOTEL_API_KEY")

if not KEY:
    sys.exit("ERROR: Set HOTEL_API_KEY in your .env file.")

session = requests.Session()
session.headers.update({
    "Authorization": "Bearer " + KEY,
    "Accept": "application/json",
    "Content-Type": "application/json"
})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("hotel.log", encoding="utf-8")
    ]
)

log = logging.getLogger("hotel-agent")

last_request = 0.0
last_hotel_minutes = None

RANK = {
    "single": 1,
    "double": 2,
    "family": 3
}

FLOOR_NUMBERS = {
    "ground": 1,
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4
}

FLOOR_TOKEN = r"(?:\d+(?:st|nd|rd|th)?|first|second|third|fourth|ground)"

POLL_INTERVAL = 0.8
BOOKING_REFRESH_INTERVAL = 40
URGENT_BOOKING_REFRESH_COOLDOWN = 5.0


def parse_hotel_minutes(value):
    if not value:
        return None
    text = str(value).strip().lower()
    match = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", text)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    ampm = match.group(3)
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute

# ============================================================
# API
# ============================================================

def acquire_instance_lock(path=".hotel-agent.lock"):
    lock_file = open(path, "a+b")
    lock_file.seek(0, os.SEEK_END)

    if lock_file.tell() == 0:
        lock_file.write(b"\0")
        lock_file.flush()

    lock_file.seek(0)

    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(
                lock_file.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB
            )
    except OSError as exc:
        lock_file.close()
        raise RuntimeError(
            "Another hotel agent is already running."
        ) from exc

    return lock_file


def api(method, path, body=None):
    global last_request, last_hotel_minutes

    method = method.upper()
    attempts = 4 if method == "GET" else 1

    for attempt in range(attempts):

        wait = 0.28 - (time.monotonic() - last_request)

        if wait > 0:
            time.sleep(wait)

        try:
            response = session.request(
                method,
                BASE + path,
                json=body,
                timeout=6
            )

            last_request = time.monotonic()

            if not response.ok:
                log.warning(
                    "%s %s HTTP %s: %s",
                    method,
                    path,
                    response.status_code,
                    response.text[:500]
                )

            response.raise_for_status()

            if not response.content:
                return {}

            payload = response.json()
            if isinstance(payload, dict) and payload.get("hotel_time"):
                parsed = parse_hotel_minutes(payload.get("hotel_time"))
                if parsed is not None:
                    last_hotel_minutes = parsed

            return payload

        except requests.RequestException as exc:

            last_request = time.monotonic()

            code = (
                exc.response.status_code
                if exc.response is not None
                else None
            )

            temporary = (
                isinstance(
                    exc,
                    (requests.Timeout, requests.ConnectionError)
                )
                or code in (429, 500, 502, 503, 504)
            )

            if temporary and attempt < attempts - 1:
                delay = min(2 ** attempt, 4)

                log.warning(
                    "Retrying GET %s in %s seconds",
                    path,
                    delay
                )

                time.sleep(delay)
                continue

            raise


def rows(obj, key):
    if isinstance(obj, list):
        return obj

    if isinstance(obj, dict):
        value = obj.get(key, [])
        return value if isinstance(value, list) else []

    return []


def action(path, body):
    result = api("POST", path, body)

    log.info(
        "ACTION %s %s => %s",
        path,
        json.dumps(body),
        json.dumps(result)
    )

    if isinstance(result, dict) and result.get("ok") is False:
        raise RuntimeError("Action rejected: " + str(result))

    return result


def get_rooms():
    return rows(api("GET", "/rooms"), "rooms")


def all_bookings():
    first = api("GET", "/bookings")
    result = list(rows(first, "bookings"))

    if isinstance(first, dict):
        pages = int(first.get("pages") or 1)

        for page in range(2, pages + 1):
            data = api("GET", f"/bookings?page={page}")
            result.extend(rows(data, "bookings"))

    return {
        str(b["booking_id"]): b
        for b in result
        if "booking_id" in b
    }


def merge_bookings(current_bookings, snapshot):
    for bid, booking in snapshot.items():
        current = current_bookings.setdefault(bid, {})
        for field, value in booking.items():
            if value not in (None, "") and current.get(field) in (None, ""):
                current[field] = value
            elif (
                field == "status"
                and value == "in_house"
                and current.get("status") == "expected"
            ):
                current["status"] = "in_house"
    return current_bookings


def room_map(rooms):
    return {
        str(r["room"]): r
        for r in rooms
        if "room" in r
    }


# ============================================================
# ROOM ALLOCATION
# ============================================================

def booking_comment(booking):
    return str(
        booking.get("comment")
        or booking.get("comments")
        or ""
    ).lower()


def needs_step_free(booking):
    if booking.get("step_free"):
        return True

    comment = booking_comment(booking)
    if not comment:
        return False

    if re.search(
        r"\b(?:wheelchair|step[- ]?free|accessible|accessibility|"
        r"mobility|no stairs|avoid stairs|unable to climb|"
        r"can(?:not|'t)\s+(?:use|do|climb)\s+stairs|"
        r"walker|walking frame|crutches|bad knees?|bad hip|"
        r"struggle\w*\s+with\s+stairs)\b",
        comment
    ):
        return True

    # Match positive requests for floor 1 / ground floor, ignoring negations
    # such as "not ground floor", "above the first floor", "avoid floor 1".
    for match in re.finditer(
        r"\b(?:ground floor|first floor|1st floor|floor\s*1)\b",
        comment
    ):
        prefix = comment[max(0, match.start() - 25):match.start()]
        if re.search(
            r"\b(?:no|not|never|avoid|except|above|higher than|"
            r"over|away from|skip)\s+(?:the\s+|on\s+(?:the\s+)?)?$",
            prefix
        ):
            continue
        return True

    return False


def floor_number(value):
    value = value.lower()
    ordinal_match = re.fullmatch(r"(\d+)(?:st|nd|rd|th)", value)
    if ordinal_match:
        return int(ordinal_match.group(1))
    if value.isdigit():
        return int(value)
    return FLOOR_NUMBERS.get(value)


def room_type_requirement(booking):
    need = RANK.get(
        str(booking.get("room_type", "")).lower(),
        1
    )

    comment = booking_comment(booking)

    if re.search(
        r"\b(?:family room|family suite|three of us|four of us|"
        r"five of us|[3-5]\s+(?:people|guests|adults)|"
        r"[2-4]\s+(?:kids|children))\b",
        comment
    ):
        need = max(need, 3)

    if re.search(
        r"\b(?:double room|double bed|queen bed|king bed|"
        r"two of us|couple|extra guest|second guest|another guest)\b",
        comment
    ):
        need = max(need, 2)

    if re.search(
        r"\b(?:bigger|larger|wider|more spacious|spacious)\s+"
        r"(?:bed|room)\b|\bmore space\b|\bupgrade\b|\btoo small\b",
        comment
    ):
        need = min(need + 1, max(RANK.values()))
    elif re.search(
        r"\b(?:sister|brother|friend|partner|spouse|wife|husband|"
        r"girlfriend|boyfriend|mother|father|mom|dad|parent|colleague)"
        r"\s+(?:is\s+)?joining(?:\s+me|\s+us)?\b|"
        r"\bjoining\s+(?:me|us)\b|"
        r"\b(?:partner|spouse|wife|husband|girlfriend|boyfriend)\b"
        r".{0,35}\b(?:got|has|had)\s+(?:the\s+)?"
        r"(?:days? off|time off|day off)\b",
        comment
    ):
        need = max(need, 2)

    return need


def choose_room(booking, rooms, blocked, exclude=None):

    exclude = str(exclude) if exclude is not None else None

    need = room_type_requirement(booking)
    comment = booking_comment(booking)
    step_free = needs_step_free(booking)

    floor_limit = None
    min_floor = None

    ceiling_match = re.search(
        rf"\b(?:nothing|no|not|never)\s+(?:above|higher than|over)\s+"
        rf"(?:the\s+)?({FLOOR_TOKEN})(?:\s+floor)?\b|"
        rf"\bno higher than\s+(?:the\s+)?({FLOOR_TOKEN})"
        rf"(?:\s+floor)?\b|"
        rf"\b(?:up to|at most|no more than|maximum)\s+(?:the\s+)?"
        rf"({FLOOR_TOKEN})(?:\s+floor)?\b|"
        rf"\b(?:floor\s*)?({FLOOR_TOKEN})(?:\s+floor)?\s+"
        rf"(?:or\s+(?:lower|below))\b",
        comment
    )

    if ceiling_match:
        parsed = floor_number(
            next(group for group in ceiling_match.groups() if group)
        )
        if parsed is not None:
            floor_limit = parsed

    below_match = re.search(
        rf"\b(?:below|under)\s+(?:the\s+)?({FLOOR_TOKEN})\s+floor\b",
        comment
    )

    if below_match:
        below_floor = floor_number(below_match.group(1))
        if below_floor is not None:
            floor_limit = (
                below_floor - 1
                if floor_limit is None
                else min(floor_limit, below_floor - 1)
            )

    if re.search(
        r"\b(?:scared of heights|afraid of heights|fear of heights|"
        r"acrophobia|vertigo)\b",
        comment
    ):
        floor_limit = 2 if floor_limit is None else min(floor_limit, 2)

    if re.search(
        r"\b(?:two|2)\s+lowest\s+(?:levels?|floors?)\b|"
        r"\blowest\s+two\s+(?:levels?|floors?)\b|"
        r"\bpanic\w*.{0,25}\blook\w*\s+down\b",
        comment
    ):
        floor_limit = 2 if floor_limit is None else min(floor_limit, 2)

    # Hard minimum floor constraints, e.g. "floor 3 or higher", "above floor 2".
    min_match = re.search(
        rf"\bfloor\s*({FLOOR_TOKEN})\s+or\s+(?:higher|above)\b|"
        rf"\b({FLOOR_TOKEN})\s+floor\s+or\s+(?:higher|above)\b|"
        rf"\bfloor\s*(\d)\+|\b(\d)(?:st|nd|rd|th)?\+\s*floor\b|"
        rf"\b(?:at least|minimum(?:\s+of)?|no lower than)\s+"
        rf"(?:the\s+)?(?:floor\s*({FLOOR_TOKEN})|({FLOOR_TOKEN})\s+floor)\b|"
        rf"\b(?:nothing|no|not|never)\s+(?:below|lower than|under)\s+"
        rf"(?:the\s+)?(?:floor\s*({FLOOR_TOKEN})|({FLOOR_TOKEN})\s+floor)\b",
        comment
    )

    if min_match:
        parsed = floor_number(
            next(group for group in min_match.groups() if group)
        )
        if parsed is not None:
            min_floor = parsed

    if re.search(
        r"\btop half of (?:the )?(?:building|hotel)\b|"
        r"\bupper half of (?:the )?(?:building|hotel)\b",
        comment
    ):
        min_floor = max(min_floor or 1, 3)

    above_match = re.search(
        rf"\b(?:above|higher than)\s+(?:the\s+)?"
        rf"(?:floor\s*({FLOOR_TOKEN})|({FLOOR_TOKEN})\s+floor)\b",
        comment
    )

    if above_match:
        # Ensure this isn't negated ("nothing above the second floor").
        prefix = comment[max(0, above_match.start() - 15):above_match.start()]
        if not re.search(r"\b(?:nothing|no|not|never)\s+$", prefix):
            above_floor = floor_number(
                next(group for group in above_match.groups() if group)
            )
            if above_floor is not None:
                min_floor = (
                    above_floor + 1
                    if min_floor is None
                    else max(min_floor, above_floor + 1)
                )

    if re.search(
        r"\b(?:no|not(?:\s+on)?|never|avoid)\s+(?:the\s+)?"
        r"(?:ground floor|first floor|1st floor|floor\s*1)\b",
        comment
    ):
        min_floor = 2 if min_floor is None else max(min_floor, 2)

    floor_match = re.search(
        r"\bfloor\s*(\d)\b|\b(\d)(?:st|nd|rd|th)?\s*floor\b|"
        r"\b(first|second|third|fourth|ground)\s+floor\b",
        comment
    )

    requested_floor = None

    if floor_match:
        prefix = comment[max(0, floor_match.start() - 20):floor_match.start()]
        if not re.search(
            r"\b(?:no|not(?:\s+on)?|never|avoid|below|under)\s+(?:the\s+)?$",
            prefix
        ):
            candidate = floor_number(
                next(group for group in floor_match.groups() if group)
            )
            if (
                candidate is not None
                and (floor_limit is None or candidate <= floor_limit)
                and (min_floor is None or candidate >= min_floor)
            ):
                requested_floor = candidate

    options = []

    for room in rooms:

        number = str(room.get("room", ""))

        if not number or number in blocked:
            continue

        if number == exclude:
            continue

        if room.get("occupied_by"):
            continue

        if not room.get("clean"):
            continue

        if room.get("cleaner_inside"):
            continue

        if room.get("out_of_service"):
            continue

        if room.get("repairing") or room.get("maintenance_inside"):
            continue

        try:
            floor = int(room.get("floor") or int(number) // 100)
            numeric_room = int(number)
        except (ValueError, TypeError):
            continue

        typ = str(room.get("type", "")).lower()
        rank = RANK.get(typ, 0)

        if rank < need:
            continue

        if step_free and floor != 1:
            continue

        if floor_limit is not None and floor > floor_limit:
            continue

        if min_floor is not None and floor < min_floor:
            continue

        preference = 0

        if requested_floor is not None:
            preference = 0 if floor == requested_floor else 1

        elif re.search(
            r"\b(?:high floor|upper floor|top floor|street noise|"
            r"traffic noise|quiet room|quiet floor)\b|"
            r"away from.{0,15}street",
            comment
        ):
            preference = -floor

        elif re.search(r"\b(?:low floor|lower floor)\b", comment):
            preference = floor

        accessible_penalty = (
            1 if floor == 1 and not step_free else 0
        )

        options.append((
            preference,
            rank - need,
            accessible_penalty,
            floor,
            numeric_room,
            room
        ))

    if not options:
        return None

    return min(options, key=lambda item: item[:-1])[-1]


# ============================================================
# GUEST MESSAGE CLASSIFICATION
# ============================================================

TOPIC_PATTERNS = {

    "room_problem": (
        r"\b(?:broken|not work\w*|doesn.?t work|isn.?t working|aren.?t working|"
        r"won.?t work|won.?t turn|won.?t open|won.?t close|won.?t lock|"
        r"stopped working|stopped cooling|stopped heating|out of order|"
        r"leak(?:s|ing|y)?|dripp\w*|fault(?:y|s)?|flicker\w*|jammed|cracked|"
        r"air[- ]?condition\w*|a/?c|heater|heating|radiator|thermostat|"
        r"not cooling|not heating|toilet|shower|drain|pipe|plumbing|"
        r"repair\w*|no hot water|cold water|no water|clog\w*|malfunction\w*|"
        r"maintenance|burning smell|spark(?:s|ing|ed)?|"
        r"electrical (?:fault|issue|problem|hazard|smell)|"
        r"mold|mould|cockroach\w*|bedbug\w*|mice|mouse|rat|pest|"
        r"(?:wi[- ]?fi|internet|tv|television|fridge|kettle|microwave|"
        r"lock|key ?card|window|door|lights?|lamp|bulb|switch|sink|faucet|"
        r"tap|bathtub|socket|outlet).{0,25}"
        r"(?:broken|dead|off|out|stuck|jammed|leak|drip|not work|"
        r"doesn.?t|isn.?t|won.?t|stopped|fault|flicker|crack|damag|smell|"
        r"cold|hot|slow|weak|no power|problem|issue|fix|repair)|"
        r"(?:broken|dead|stuck|jammed|leaky|faulty|flickering|cracked|"
        r"damaged|blocked|clogged|loose).{0,20}"
        r"(?:wi[- ]?fi|internet|tv|television|fridge|kettle|microwave|"
        r"lock|key ?card|window|door|lights?|lamp|bulb|switch|sink|faucet|"
        r"tap|bathtub|socket|outlet|mattress|curtain|blind)|"
        r"no funciona|no funcionan|poca agua|poco agua|averiad\w*|ducha|"
        r"fuga|gotea|roto|rota|calefacci[oó]n|aire acondicionado|arreglar\w*|"
        r"ne fonctionne pas|cass[eé]e?|douche|fuite|eau chaude|chauffage|"
        r"climatisation|funktioniert nicht|kaputt|dusche|heizung|"
        r"klimaanlage|non funziona|rotto|rotta|doccia|riscaldamento|"
        r"aria condizionata|n[aã]o funciona|quebrad\w*|chuveiro|vazamento)\b"
    ),

    "noise": (
        r"\b(?:noise|noisy|loud|loudly|disturbance|can.?t sleep|"
        r"cannot sleep|keep(?:ing|s)? (?:me|us) awake|kept (?:me|us) awake|"
        r"bass|subwoofer|"
        r"shout(?:s|ing|ed)?|yell(?:s|ing|ed)?|scream(?:s|ing|ed)?|"
        r"party|parties|banging|stomping|drilling|construction|"
        r"barking|arguing|slamming|people next door|thin walls|"
        r"woken(?:\s+up)?|woke (?:me|us|my|our)\b|"
        r"loud music|ruido|ruidoso|bruit|bruyant|l[aä]rm|laut|"
        r"rumore|rumoroso|barulho)\b"
    ),

    "late_arrival": (
        r"\b(?:late arrival|late check[- ]?in|check[- ]?in late|"
        r"running late|stuck behind.{0,30}(?:accident|traffic)|"
        r"(?:a bit|a little|bit|little)?\s*later than "
        r"(?:we (?:said|expected)|planned|expected)|"
        r"arriv\w*.{0,30}(?:late|midnight|after\s+(?:9|10|11|12)\s*p\.?m\.?|"
        r"(?:2[0-3]|0?0):\d{2})|"
        r"(?:flight|train|bus|ferry|coach).{0,25}(?:delayed|late|cancelled)|"
        r"delayed.{0,30}(?:flight|train|bus|arrival|arrive|get(?:ting)?\s+"
        r"(?:there|to you|in)|reach|check[- ]?in)|"
        r"(?:get(?:ting)?\s+(?:there|to you|in)|reach(?:\s+you)?)"
        r".{0,25}(?:late|midnight|(?:9|10|11|12)\s*p\.?m\.?|"
        r"(?:2[0-3]|0?0):\d{2})|"
        r"llegar\w*\s+tarde|llegada tard[ií]a|vuelo retrasado|"
        r"arriver\w*\s+tard|vol retard[eé]|sp[aä]t ankommen|versp[aä]t\w*|"
        r"arrivo in ritardo|chegar\w*\s+tarde|voo atrasado)\b"
    ),

    "early_checkin": (
        r"\b(?:early check[- ]?in|check[- ]?in early|"
        r"arriv\w*.{0,25}early|before check[- ]?in|"
        r"ahead of check[- ]?in|earlier than check[- ]?in|"
        r"get into (?:the|my|our) room.{0,25}(?:early|before)|"
        r"sooner than (?:planned|expected)|earlier than planned|"
        r"ahead of schedule|"
        r"drop (?:off )?(?:my|our|the) (?:bags?|luggage).{0,20}early|"
        r"room.{0,15}ready.{0,15}(?:early|before)|"
        r"check[- ]?in anticipad\w*|llegar antes|temprano|"
        r"arriver t[oô]t|enregistrement anticip[eé]|fr[uü]h einchecken|"
        r"check[- ]?in anticipato|arrivare presto|chegar cedo)\b"
    ),

    "refund": (
        r"\b(?:refund\w*|money back|reimburs\w*|compensat\w*|"
        r"free night\w*|free of charge|"
        r"amount.{0,25}(?:returned|refunded)|"
        r"(?:returned|refunded).{0,25}amount|"
        r"waive.{0,15}(?:charge|fee|night)|chargeback|"
        r"double[- ]?charg\w*|charged twice|overcharg\w*|pay me back|"
        r"discount.{0,25}(?:issue|problem|inconvenience|sorry|complaint|"
        r"last night|this night)|"
        r"reembols\w*|devoluci[oó]n|devolver.{0,15}dinero|"
        r"rembours\w*|r[uü]ckerstatt\w*|erstatt\w*|rimbors\w*|estorn\w*)\b"
    ),

    "lost_property": (
        r"\b(?:lost|left (?:my|a|the|our|his|her)|"
        r"missing (?:my|a|the|our|his|her)|forgot|forgotten|"
        r"misplaced|left behind|handed (?:it|them) in|"
        r"olvid[eé]|perd[ií]|dej[eé]|oubli[eé]|perdu|laiss[eé]|"
        r"vergessen|verloren|dimenticat\w*|perso|esqueci|perdi)\b"
    ),

    "safety": (
        r"\b(?:unsafe|danger(?:ous)?|injur(?:y|ed|ies|ing)?|hurt(?:s|ing)?|"
        r"fire|smoke|smoking|gas leak|smell.{0,15}gas|carbon monoxide|"
        r"co alarm|electric shock|electrocut\w*|"
        r"exposed (?:wire|wiring|cable)s?|live wire|"
        r"flood(?:s|ed|ing)?|slip(?:ped|pery|ping)|"
        r"slip (?:and fall|hazard)|hazard(?:ous)?|"
        r"threat\w*|attack\w*|assault\w*|weapon\w*|intruder|break[- ]?in|"
        r"harass\w*|bleed(?:ing)?|blood|emergency|medical|ambulance|"
        r"unconscious|fainted|choking|chest pain|can.?t breathe|"
        r"difficulty breathing|allergic|poison\w*|"
        r"stuck in|locked in|trapped|broken glass|shattered glass|"
        r"burning smell|smell.{0,15}burning|spark(?:s|ing|ed)?|"
        r"electrical (?:hazard|fire|shock|fault|smell|spark|issue|problem)|"
        r"fell|fallen|fuego|incendio|humo|fuga de gas|peligro|herid\w*|"
        r"emergencia|olor a quemado|chispas|feu|fum[eé]e|fuite de gaz|"
        r"bless[eé]|urgence|odeur de br[uû]l[eé]|feuer|rauch|gasleck|"
        r"gefahr|verletzt|notfall|brandgeruch|fuoco|fumo|fuga di gas|"
        r"pericolo|ferit\w*|emergenza|fogo|fuma[cç]a|vazamento de g[aá]s|"
        r"perigo|emerg[eê]ncia)\b"
    )
}


def topics_for(text):

    text = text.lower()

    topics = [
        topic
        for topic, pattern in TOPIC_PATTERNS.items()
        if re.search(pattern, text)
    ]

    if (
        "refund" in topics
        and re.search(
            r"\brefund\b.{0,45}\bfrom\s+(?:my|our)\s+"
            r"(?:last|previous)\s+hotel\b.{0,35}\b"
            r"(?:came through|arrived|was received|has cleared|went through)\b",
            text
        )
        and not re.search(
            r"\b(?:i want|i need|please|can you|could you|would you|"
            r"request(?:ing)?|give me)\b.{0,35}\b"
            r"(?:refund|money back|reimbursement|compensation)\b|"
            r"\brefund me\b",
            text
        )
    ):
        topics.remove("refund")

    if (
        "?" in text
        or "\u00bf" in text
        or re.search(
            r"\b(?:can i|could i|can we|could we|would you|will someone|"
            r"what time|when is|when does|how do|how much|how can|"
            r"where is|is there|are there|do you|does the|please tell)\b",
            text
        )
    ):
        topics.append("question")

    return topics or ["question"]


def reply_message(data):

    text = str(data.get("text", ""))
    topics = topics_for(text)

    escalate = (
        "refund" in topics or "safety" in topics
    )

    responses = []

    if "safety" in topics:
        responses.append(
            "I am sorry about this safety concern. "
            "I am escalating it to the manager immediately. "
            "Please move away from any immediate danger."
        )

    if "refund" in topics:
        responses.append(
            "I understand your refund request. "
            "I am referring it to the manager for review. "
            "Only the manager can approve a refund."
        )

    if "room_problem" in topics:
        responses.append(
            "I am sorry about the room issue. "
            "I will arrange for our maintenance team "
            "to look into it."
        )

    if "noise" in topics:
        responses.append(
            "I apologize for the noise. "
            "Our team will look into the disturbance."
        )

    if "late_arrival" in topics:
        responses.append(
            "Thank you for letting us know "
            "about your late arrival."
        )

    if "early_checkin" in topics:
        responses.append(
            "We will do our best to accommodate early "
            "check-in, subject to room availability."
        )

    if "lost_property" in topics:
        responses.append(
            "We will check with our team for your "
            "missing item. Please share a description "
            "and where you last saw it."
        )

    if "question" in topics:
        responses.append(
            "Thank you for your question. "
            "Our front desk will help with the details."
        )

    action("/reply", {
        "message_id": data["message_id"],
        "text": " ".join(responses),
        "topics": topics,
        "escalate": escalate
    })


def message_priority(data):
    topics = topics_for(str(data.get("text", "")))
    safety_rank = 0 if "safety" in topics else 1
    occurred_at = parse_hotel_minutes(data.get("_occurred_at"))
    return (
        safety_rank,
        occurred_at if occurred_at is not None else 24 * 60
    )


# ============================================================
# NOTICE MANAGEMENT
# ============================================================

def extract_notice_rooms(text):
    lower = text.lower()
    rooms = set(re.findall(r"\b[1-4]0[1-5]\b", lower))

    for start_s, end_s in re.findall(
        r"\b([1-4]0[1-5])\s*(?:-|–|—|to|through)\s*([1-4]0[1-5])\b",
        lower
    ):
        start, end = int(start_s), int(end_s)
        if start > end:
            start, end = end, start
        for num in range(start, end + 1):
            floor, unit = divmod(num, 100)
            if 1 <= floor <= 4 and 1 <= unit <= 5:
                rooms.add(str(num))

    if not rooms:
        constrained_floors = set()
        above_floor = re.search(
            rf"\b(?:above|higher than|over)\s+(?:the\s+)?"
            rf"(?:floor\s*)?({FLOOR_TOKEN})(?:\s+floor)?\b",
            lower
        )
        below_floor = re.search(
            rf"\b(?:below|lower than|under)\s+(?:the\s+)?"
            rf"(?:floor\s*)?({FLOOR_TOKEN})(?:\s+floor)?\b",
            lower
        )
        if above_floor:
            floor = floor_number(above_floor.group(1))
            if floor is not None:
                constrained_floors.update(range(floor + 1, 5))

        if below_floor:
            floor = floor_number(below_floor.group(1))
            if floor is not None:
                constrained_floors.update(range(1, floor))

        if re.search(r"\b(?:above|higher than|over)\s+(?:that|this)\s+floor\b", lower):
            relation = re.search(
                r"\b(?:above|higher than|over)\s+(?:that|this)\s+floor\b",
                lower
            )
            previous_floors = list(re.finditer(
                rf"\bfloor\s*({FLOOR_TOKEN})\b|"
                rf"\b({FLOOR_TOKEN})\s+floor\b",
                lower[:relation.start()]
            ))
            if previous_floors:
                previous = previous_floors[-1]
                floor = floor_number(
                    next(group for group in previous.groups() if group)
                )
                if floor is not None:
                    constrained_floors.update(range(floor + 1, 5))

        if constrained_floors:
            for floor in constrained_floors:
                for unit in range(1, 6):
                    rooms.add(f"{floor}0{unit}")
            return rooms

    all_floors = bool(re.search(
        r"\b(?:every|each|all)\s+floors?\b|"
        r"\bon all floors\b|"
        r"\bsame room on (?:every|each) floor\b",
        lower
    ))
    above = bool(re.search(r"\b(?:directly\s+)?above\b", lower))
    below = bool(re.search(r"\b(?:directly\s+)?below\b", lower))
    same_stack = bool(re.search(
        r"\b(?:same|corresponding|vertically aligned)\s+"
        r"(?:room\s+)?(?:stack|column|floor)\b|"
        r"\bsame room on (?:every|each|all) floors?\b",
        lower
    ))

    if (above or below or same_stack) and rooms:
        for room in list(rooms):
            floor, unit = divmod(int(room), 100)
            floors = (
                range(1, 5)
                if all_floors or same_stack
                else (
                    ([floor + 1] if above and floor < 4 else [])
                    + ([floor - 1] if below and floor > 1 else [])
                )
            )
            for stack_floor in floors:
                rooms.add(f"{stack_floor}{unit:02d}")

    # Only expand whole floors when no specific room numbers were given.
    if not rooms:
        for match in re.finditer(
            rf"\b(?:(?:entire|whole|all(?: rooms)? on(?: the)?)\s+)?"
            rf"(?:floor\s*({FLOOR_TOKEN})|({FLOOR_TOKEN})\s+floor)\b",
            lower
        ):
            token = next(g for g in match.groups() if g)
            floor = floor_number(token)
            if floor is not None and 1 <= floor <= 4:
                for unit in range(1, 6):
                    rooms.add(f"{floor}0{unit}")

    return rooms


def parse_notice_end_minutes(text, occurred_at=None):
    lower = text.lower()

    full_day_state = re.search(
        r"\b(?:all day|for the rest of (?:the )?day|"
        r"for (?:the )?rest of today|"
        r"for the remainder of (?:the )?day|"
        r"for the remainder of today|throughout the day|"
        r"until the end of (?:the )?day)\b|"
        r"\b(?:empty|vacant|unoccupied|clear)\b.{0,18}\btoday\b|"
        r"\b(?:stay|remain|keep|leave)\b.{0,40}\b"
        r"(?:empty|vacant|unoccupied|clear)\b.{0,18}\btoday\b|"
        r"\b(?:stay|remain)\s+that way\s+today\b",
        lower
    )
    if full_day_state:
        return None

    # Pattern: "between 17:00 and 18:00"
    between = re.search(
        r"\bbetween\s+(\d{1,2}:\d{2}(?:\s*(?:am|pm))?)\s+and\s+"
        r"(\d{1,2}:\d{2}(?:\s*(?:am|pm))?)\b",
        lower
    )
    if between:
        return parse_hotel_minutes(between.group(2))

    # Pattern: "at 17:00 ... for one hour / for 2 hours / for 30 minutes"
    at_match = re.search(
        r"\b(?:at|from|starting at)\s+(\d{1,2}:\d{2}(?:\s*(?:am|pm))?)\b",
        lower
    )
    dur_match = re.search(
        r"\bfor\s+(one|two|three|four|five|half(?:\s+an)?|\d+)\s*"
        r"(hours?|hrs?|minutes?|mins?)\b",
        lower
    )
    if at_match and dur_match:
        start = parse_hotel_minutes(at_match.group(1))
        word = dur_match.group(1)
        unit = dur_match.group(2)
        word_map = {
            "one": 1,
            "two": 2,
            "three": 3,
            "four": 4,
            "five": 5,
            "half": 0.5,
            "half an": 0.5,
        }
        amount = word_map.get(word)
        if amount is None:
            try:
                amount = float(word)
            except ValueError:
                amount = None
        if start is not None and amount is not None:
            delta = amount * 60 if unit.startswith("h") else amount
            return int(start + delta)

    # Pattern: "until 18:00" / "till 18:00" (only if not "must be empty until"
    # vs "empty by 17:00", both safe to treat as end_time when explicitly "until").
    until_match = re.search(
        r"\b(?:until|till|reopen\w*\s+at)\s+"
        r"(\d{1,2}:\d{2}(?:\s*(?:am|pm))?)\b",
        lower
    )
    if until_match:
        end = parse_hotel_minutes(until_match.group(1))
        occ = parse_hotel_minutes(occurred_at)
        if end is not None and (occ is None or end > occ):
            return end

    return None


def handle_notice(data, notices, occurred_at=None):

    text = str(data.get("text", ""))

    log.warning("=" * 60)
    log.warning("NOTICE RECEIVED (at %s): %s", occurred_at or "?", text)
    log.warning("=" * 60)

    numbers = extract_notice_rooms(text)

    if not numbers:
        log.warning(
            "ACTION REQUIRED (MANUAL REVIEW): "
            "Notice contains no recognized room numbers or floors: %s",
            text
        )
        return

    action_pattern = (
        r"empty|vacant|vacate|clean|evacuat|out of order|out of service|"
        r"closed|shut|move\b.{0,50}\b(?:out|away|elsewhere)\b|"
        r"need(?:s)? to be moved|must be moved|relocat\w*|transfer\w*|"
        r"reassign\w*|clear(?:ed)?|keep\b.{0,20}\b(?:clear|free|vacant|empty)\b|"
        r"do not use|unusable|pipe|leak|flood|fumigat|"
        r"pest|paint|renov|inspect|reserv|block|unavailable|no guest|"
        r"no new (?:guest|arrival|booking)|"
        r"nobody new can be sent|no one new can be sent|"
        r"(?:nobody|no one).{0,40}\b"
        r"(?:can|may|should|cannot|can't|can not|must not|may not)\s+"
        r"(?:stay|sleep|be housed)|"
        r"need(?:s)? another room"
    )

    if not re.search(action_pattern, text, re.I):
        log.warning(
            "ACTION REQUIRED (MANUAL REVIEW): "
            "Notice requires manual interpretation: %s",
            text
        )
        return

    no_new_only = bool(
        re.search(
            r"no new (?:guest|arrival|booking)|"
            r"nobody new can be sent|no one new can be sent|"
            r"do not (?:put|assign) new",
            text,
            re.I
        )
        and not re.search(
            r"move|relocat|transfer|reassign|another room|vacat|empty|"
            r"evacuat|clear|"
            r"out of (?:order|service)|"
            r"closed|shut|flood|leak|pipe|unusable|fumigat",
            text,
            re.I
        )
    )

    end_minutes = parse_notice_end_minutes(text, occurred_at=occurred_at)

    notice_id = str(
        data.get("notice_id")
        or data.get("id")
        or text
    )

    notices[notice_id] = {
        "rooms": set(numbers),
        "text": text,
        "data": data,
        "clean_dispatched": set(),
        "moved": set(),
        "original_rooms": {},
        "move_existing": not no_new_only,
        "end_minutes": end_minutes,
        "occurred_at": occurred_at,
    }

    log.warning(
        "Notice rooms reserved: %s (move_existing=%s, end_minutes=%s)",
        sorted(numbers),
        not no_new_only,
        end_minutes
    )


def notice_is_active(notice, hotel_minutes=None):
    end_minutes = notice.get("end_minutes")
    if end_minutes is not None and hotel_minutes is not None:
        return hotel_minutes < end_minutes + 5
    return True


def blocked_rooms(notices, hotel_minutes=None):

    blocked = set()

    for notice in notices.values():
        if notice_is_active(notice, hotel_minutes):
            blocked.update(notice["rooms"])

    return blocked


def restore_notice_guests(
    bookings,
    rooms,
    notices,
    hotel_minutes=None,
    move_targets=None
):
    blocked = blocked_rooms(notices, hotel_minutes)
    lookup = room_map(rooms)

    if move_targets is None:
        move_targets = {}

    for notice in notices.values():
        if notice_is_active(notice, hotel_minutes):
            continue

        original_rooms = notice.get("original_rooms", {})
        for bid, original in list(original_rooms.items()):
            if any(
                notice_is_active(active_notice, hotel_minutes)
                and bid in active_notice.get("original_rooms", {})
                for active_notice in notices.values()
            ):
                continue

            booking = bookings.get(bid)
            if not booking or booking.get("status") in (
                "cancelled",
                "checked_out",
            ):
                continue

            current_room = next(
                (
                    room
                    for room in rooms
                    if occupied_by_booking(room, bid, booking)
                ),
                None
            )
            if not current_room and booking.get("status") == "in_house":
                current_room = lookup.get(str(booking.get("room") or ""))
                if current_room and not current_room.get("occupied_by"):
                    current_room = None
            if not current_room:
                continue

            if str(current_room.get("room")) == str(original):
                original_rooms.pop(bid, None)
                notice.get("moved", set()).discard(bid)
                continue

            target = lookup.get(str(original))
            if (
                not target
                or str(original) in blocked
                or choose_room(booking, [target], blocked) is None
            ):
                continue

            current_room_copy = dict(current_room)
            current_room_copy["occupied_by"] = None
            current_room_copy["clean"] = True
            current_room_copy["cleaner_inside"] = None
            has_upcoming_room_need = False
            for waiting_bid, waiting in bookings.items():
                if (
                    waiting_bid == bid
                    or waiting.get("status") in (
                        "cancelled",
                        "checked_out",
                        "in_house",
                    )
                    or waiting.get("room") not in (None, "")
                    or hotel_minutes is None
                ):
                    continue

                arrival = parse_hotel_minutes(
                    waiting.get("arrival_time")
                )
                if arrival is None or arrival - hotel_minutes < 60:
                    continue

                if choose_room(waiting, rooms, blocked) is not None:
                    continue

                if choose_room(
                    waiting,
                    [current_room_copy],
                    blocked
                ) is not None:
                    has_upcoming_room_need = True
                    break

            if not has_upcoming_room_need:
                continue

            try:
                action("/assign", {
                    "booking_id": booking["booking_id"],
                    "room": target["room"],
                })
            except requests.RequestException:
                log.warning(
                    "Notice return delayed for booking %s",
                    bid
                )
                rooms = get_rooms()
                lookup = room_map(rooms)
                target = lookup.get(str(original))
                if not target or not occupied_by_booking(target, bid, booking):
                    continue

            booking["room"] = target["room"]
            booking["status"] = "in_house"
            move_targets.pop(bid, None)

            for tracked_notice in notices.values():
                tracked_notice.get("original_rooms", {}).pop(bid, None)
                tracked_notice.get("moved", set()).discard(bid)

            log.info(
                "NOTICE RETURN: booking %s to original room %s",
                bid,
                original
            )
            rooms = get_rooms()
            lookup = room_map(rooms)

    return rooms


def move_notice_guests(
    bookings,
    rooms,
    notices,
    hotel_minutes=None,
    move_targets=None
):

    blocked = blocked_rooms(notices, hotel_minutes)

    rooms = restore_notice_guests(
        bookings,
        rooms,
        notices,
        hotel_minutes=hotel_minutes,
        move_targets=move_targets
    )

    if not blocked:
        return rooms

    if move_targets is None:
        move_targets = {}

    lookup = room_map(rooms)

    for bid, booking in bookings.items():

        if booking.get("status") in ("cancelled", "checked_out"):
            continue

        current = str(booking.get("room") or "")
        current_room = lookup.get(current)
        current_matches_booking = bool(
            current_room
            and current_room.get("occupied_by")
            and (
                (
                    booking.get("status") == "in_house"
                    and not booking.get("guest")
                )
                or occupied_by_booking(current_room, bid, booking)
            )
        )
        if not current_matches_booking:
            current_room = next(
                (
                    room
                    for room in rooms
                    if occupied_by_booking(room, bid, booking)
                ),
                None
            )
            if not current_room:
                continue
            current = str(current_room.get("room") or "")

        applicable_notices = [
            notice
            for notice in notices.values()
            if notice_is_active(notice, hotel_minutes)
            and notice.get("move_existing", True)
            and current in notice["rooms"]
            and bid not in notice["moved"]
        ]

        if not applicable_notices:
            continue

        destination_number = move_targets.get(bid)
        if destination_number is None:
            destination = choose_room(
                booking,
                rooms,
                blocked,
                exclude=current
            )

            if not destination:
                log.warning(
                    "NOTICE: No suitable alternative for booking %s",
                    bid
                )
                continue

            destination_number = destination["room"]
            move_targets[bid] = destination_number

        try:
            action("/assign", {
                "booking_id": booking["booking_id"],
                "room": destination_number
            })

            log.info(
                "NOTICE MOVE: booking %s from %s to %s",
                bid,
                current,
                destination_number
            )

            booking["room"] = destination_number
            booking["status"] = "in_house"
            move_targets.pop(bid, None)

            for notice in applicable_notices:
                notice["moved"].add(bid)
                notice.setdefault("original_rooms", {}).setdefault(
                    bid,
                    current
                )

            rooms = get_rooms()
            lookup = room_map(rooms)

        except requests.HTTPError as exc:
            code = (
                exc.response.status_code
                if exc.response is not None
                else None
            )
            rooms = get_rooms()
            lookup = room_map(rooms)
            target = lookup.get(str(destination_number))
            if target and occupied_by_booking(target, bid, booking):
                booking["room"] = destination_number
                booking["status"] = "in_house"
                move_targets.pop(bid, None)
                for notice in applicable_notices:
                    notice["moved"].add(bid)
            elif code in (400, 404, 409, 422):
                move_targets.pop(bid, None)
            log.warning(
                "Notice move delayed for booking %s",
                bid
            )

        except requests.RequestException:
            log.warning(
                "Notice move delayed for booking %s",
                bid
            )
            rooms = get_rooms()
            lookup = room_map(rooms)
            target = lookup.get(str(destination_number))
            if target and occupied_by_booking(target, bid, booking):
                booking["room"] = destination_number
                booking["status"] = "in_house"
                move_targets.pop(bid, None)
                for notice in applicable_notices:
                    notice["moved"].add(bid)
            elif target and (
                target.get("occupied_by")
                or not target.get("clean")
                or target.get("cleaner_inside")
            ):
                move_targets.pop(bid, None)

    return rooms


# ============================================================
# CLEANING
# ============================================================

def occupied_by_booking(room, bid, booking):
    occ = room.get("occupied_by")
    if not occ:
        return False
    occ_str = str(occ).strip().lower()
    guest = str(booking.get("guest") or "").strip().lower()
    return occ_str == str(bid).strip().lower() or (
        bool(guest) and occ_str == guest
    )


def room_helps_waiting_guest(room, pending, bookings):
    if not pending or not bookings:
        return False
    for bid in pending:
        booking = bookings.get(bid)
        if not booking:
            continue
        clean_room = dict(room)
        clean_room["clean"] = True
        clean_room["occupied_by"] = None
        if choose_room(booking, [clean_room], set()) is None:
            continue
        return True
    return False


def clean_rooms(
    rooms,
    notices,
    cleaning_retry,
    hotel_minutes=None,
    pending=None,
    bookings=None,
    cleaner_state=None
):

    if cleaner_state is not None:
        if time.monotonic() < cleaner_state.get("busy_until", 0.0):
            return

    priority = blocked_rooms(notices, hotel_minutes)

    ordered = sorted(
        rooms,
        key=lambda r: (
            str(r.get("room")) not in priority,
            not room_helps_waiting_guest(r, pending, bookings),
            str(r.get("room"))
        )
    )

    for room in ordered:

        number = str(room.get("room", ""))

        if not number:
            continue

        if room.get("occupied_by"):
            continue

        if room.get("cleaner_inside"):
            continue

        if room.get("clean"):
            continue

        if time.monotonic() < cleaning_retry.get(number, 0):
            continue

        try:
            action("/clean", {
                "room": room["room"]
            })

            cleaning_retry[number] = time.monotonic() + 10

            log.info("CLEANING DISPATCHED: %s", number)

        except requests.HTTPError as exc:
            body = (
                exc.response.text.lower()
                if exc.response is not None
                else ""
            )
            if "no cleaner is free" in body:
                if cleaner_state is not None:
                    cleaner_state["busy_until"] = time.monotonic() + 3.0
                log.info("Cleaning dispatch delayed.")
                break
            cleaning_retry[number] = time.monotonic() + 5
            log.info("Cleaning dispatch delayed for %s.", number)

        except requests.RequestException:
            cleaning_retry[number] = time.monotonic() + 3

            log.info("Cleaning dispatch delayed.")
            break


# ============================================================
# MAINTENANCE
# ============================================================

def dispatch_repairs(
    bookings,
    repair_requests,
    repair_sent,
    repair_retry=None,
    repair_state=None
):

    if repair_state is not None:
        if time.monotonic() < repair_state.get("busy_until", 0.0):
            return

    if repair_retry is None:
        repair_retry = {}

    ordered_requests = sorted(
        repair_requests.items(),
        key=lambda item: message_priority(item[1])
    )

    for mid, data in ordered_requests:

        if mid in repair_sent:
            repair_requests.pop(mid, None)
            continue

        if time.monotonic() < repair_retry.get(mid, 0.0):
            continue

        bid = str(data.get("booking_id") or "")
        booking = bookings.get(bid, {})
        room = booking.get("room") or data.get("_room")

        if not room:
            text_match = re.search(
                r"\broom\s+([1-4]0[1-5])\b",
                str(data.get("text", "")),
                re.I
            )
            if text_match:
                room = int(text_match.group(1))

        if not room:
            continue

        try:
            action("/repair", {
                "room": room
            })

            repair_sent.add(mid)
            repair_requests.pop(mid, None)

            log.info(
                "REPAIR DISPATCHED: room %s",
                room
            )

        except requests.HTTPError as exc:
            body = (
                exc.response.text.lower()
                if exc.response is not None
                else ""
            )
            if "busy" in body:
                if repair_state is not None:
                    repair_state["busy_until"] = time.monotonic() + 3.0
                log.warning(
                    "Repair person busy; delaying room %s",
                    room
                )
                break
            repair_retry[mid] = time.monotonic() + 4.0
            log.warning(
                "Repair dispatch delayed for room %s",
                room
            )

        except requests.RequestException:
            repair_retry[mid] = time.monotonic() + 3.0
            log.warning(
                "Repair dispatch delayed for room %s",
                room
            )


# ============================================================
# EVENT PROCESSING
# ============================================================

def process_events(
    cursor,
    pending,
    messages,
    notices,
    assigned,
    bookings,
    replied_messages=None,
    cleaner_state=None,
    repair_state=None
):

    for _ in range(10):

        event_data = api(
            "GET",
            f"/events?after={cursor}"
        )

        events = rows(event_data, "events")

        for event in events:

            typ = event.get("type")
            data = event.get("data") or {}
            bid = str(data.get("booking_id") or "")
            occurred_at = event.get("occurred_at")

            log.info(
                "EVENT: %s at %s %s",
                typ,
                occurred_at or "?",
                json.dumps(data)
            )

            if typ == "guest.arrived":

                if bid:
                    pending[bid] = data

            elif typ in ("booking.created", "booking.changed"):

                if bid:
                    bookings.setdefault(bid, {}).update(data)

                if typ == "booking.changed" and bid in pending:
                    pending[bid].update(data)

            elif typ in (
                "booking.cancelled",
                "guest.checked_out"
            ):

                pending.pop(bid, None)
                assigned.discard(bid)
                if typ == "booking.cancelled" and bid in bookings:
                    bookings[bid]["status"] = "cancelled"
                elif typ == "guest.checked_out" and bid in bookings:
                    bookings[bid]["status"] = "checked_out"

            elif typ == "message.received":

                mid = data.get("message_id")

                if mid is not None:
                    mid_str = str(mid)
                    if (
                        replied_messages is None
                        or mid_str not in replied_messages
                    ):
                        msg_copy = dict(data)
                        if occurred_at is not None:
                            msg_copy["_occurred_at"] = occurred_at
                        if bid and bookings.get(bid, {}).get("room"):
                            msg_copy["_room"] = bookings[bid]["room"]
                        messages[mid_str] = msg_copy

            elif typ == "cleaning.finished":

                if cleaner_state is not None:
                    cleaner_state["busy_until"] = 0.0

            elif typ == "repair.finished":

                if repair_state is not None:
                    repair_state["busy_until"] = 0.0

            elif typ == "notice":

                handle_notice(data, notices, occurred_at=occurred_at)

        if not isinstance(event_data, dict):
            break

        next_cursor = event_data.get("next")

        if next_cursor is None:
            next_cursor = event_data.get("next_after")

        if next_cursor is None:
            next_cursor = event_data.get("after")

        if next_cursor is None:
            if events:
                log.warning(
                    "No pagination cursor returned. "
                    "Check /events response format."
                )
            break

        if str(next_cursor) == str(cursor):
            break

        cursor = next_cursor

        if len(events) < 50:
            break

    return cursor


# ============================================================
# ASSIGN ARRIVING GUESTS
# ============================================================

def assign_guests(
    pending,
    bookings,
    rooms,
    notices,
    assigned,
    assignment_targets,
    hotel_minutes=None
):

    blocked = blocked_rooms(notices, hotel_minutes)

    # Prioritize accessibility requirements.
    ordered = sorted(
        list(pending),
        key=lambda bid: (
            0 if needs_step_free(bookings.get(bid, {})) else 1,
            -room_type_requirement(bookings.get(bid, {})),
        )
    )

    for bid in ordered:

        booking = bookings.get(bid)

        if not booking:
            continue

        if bid in assigned:
            pending.pop(bid, None)
            continue

        if booking.get("room") not in (None, ""):
            assigned.add(bid)
            pending.pop(bid, None)
            continue

        destination_number = assignment_targets.get(bid)
        if destination_number is None:
            destination = choose_room(
                booking,
                rooms,
                blocked
            )

            if not destination:

                log.warning(
                    "WAITING: No suitable room for booking %s",
                    bid
                )

                continue

            destination_number = destination["room"]
            assignment_targets[bid] = destination_number

        try:
            action("/assign", {
                "booking_id": booking["booking_id"],
                "room": destination_number
            })

            assigned.add(bid)
            pending.pop(bid, None)
            booking["room"] = destination_number
            booking["status"] = "in_house"
            assignment_targets.pop(bid, None)

            log.info(
                "ASSIGNED: booking %s -> room %s",
                bid,
                destination_number
            )

            # Prevent assigning the same room twice.
            rooms = get_rooms()

        except requests.HTTPError as exc:

            code = (
                exc.response.status_code
                if exc.response is not None
                else None
            )

            log.warning(
                "Assignment delayed for booking %s",
                bid
            )

            # Refresh in case the server accepted the action.
            rooms = get_rooms()
            target = room_map(rooms).get(str(destination_number))
            if target and occupied_by_booking(target, bid, booking):
                assigned.add(bid)
                pending.pop(bid, None)
                booking["room"] = destination_number
                booking["status"] = "in_house"
                assignment_targets.pop(bid, None)
            elif code in (400, 404, 409, 422):
                assignment_targets.pop(bid, None)

        except requests.RequestException:

            log.warning(
                "Assignment delayed for booking %s",
                bid
            )

            # Refresh in case the server accepted the action.
            rooms = get_rooms()
            target = room_map(rooms).get(str(destination_number))
            if target and occupied_by_booking(target, bid, booking):
                assigned.add(bid)
                pending.pop(bid, None)
                booking["room"] = destination_number
                booking["status"] = "in_house"
                assignment_targets.pop(bid, None)
            elif target and (
                (target.get("occupied_by") and not occupied_by_booking(target, bid, booking))
                or not target.get("clean")
                or target.get("cleaner_inside")
                or str(destination_number) in blocked
            ):
                assignment_targets.pop(bid, None)

    return rooms


# ============================================================
# MAIN LOOP
# ============================================================

def main():

    try:
        _instance_lock = acquire_instance_lock()
    except RuntimeError as exc:
        log.error("%s", exc)
        return
    atexit.register(_instance_lock.close)

    cursor = 0

    pending = {}
    messages = {}
    replied_messages = set()
    notices = {}
    known_notice_count = 0

    repair_requests = {}
    repair_sent = set()
    repair_retry = {}
    repair_state = {"busy_until": 0.0}

    assigned = set()
    assignment_targets = {}
    notice_move_targets = {}
    cleaning_retry = {}
    cleaner_state = {"busy_until": 0.0}

    bookings = {}
    last_book_refresh = 0.0

    log.info("=" * 55)
    log.info("HOTEL AGENT STARTED")
    log.info("Running script: %s", os.path.abspath(__file__))
    log.info("=" * 55)

    while True:

        try:

            status = api("GET", "/status")

            if (
                status.get("finished")
                or status.get("status") in (
                    "finished",
                    "completed",
                    "ended"
                )
            ):
                log.info("Hotel day finished.")
                break

            # Read all new events.
            cursor = process_events(
                cursor,
                pending,
                messages,
                notices,
                assigned,
                bookings,
                replied_messages=replied_messages,
                cleaner_state=cleaner_state,
                repair_state=repair_state
            )

            # Reply to guest messages.
            ordered_messages = sorted(
                messages.items(),
                key=lambda item: message_priority(item[1])
            )

            for mid, data in ordered_messages:

                if mid in replied_messages:
                    messages.pop(mid, None)
                    continue

                topics = topics_for(
                    str(data.get("text", ""))
                )

                if "room_problem" in topics and mid not in repair_sent:
                    repair_requests[mid] = data

                try:
                    reply_message(data)
                    replied_messages.add(mid)
                    messages.pop(mid, None)

                except requests.HTTPError as exc:

                    code = (
                        exc.response.status_code
                        if exc.response is not None
                        else None
                    )

                    if code == 409:
                        log.warning(
                            "Reply conflict for message %s",
                            mid
                        )
                        replied_messages.add(mid)
                        messages.pop(mid, None)

                    else:
                        log.warning(
                            "Reply delayed for %s",
                            mid
                        )

                except requests.RequestException:
                    log.warning(
                        "Reply temporarily delayed for %s",
                        mid
                    )

            # Refresh booking data regularly, or promptly for unknown arrivals / new notices.
            now = time.monotonic()
            need_urgent_refresh = (
                len(notices) > known_notice_count
                or any(bid not in bookings for bid in pending)
            )
            if (
                not bookings
                or now - last_book_refresh > BOOKING_REFRESH_INTERVAL
                or (
                    need_urgent_refresh
                    and now - last_book_refresh > URGENT_BOOKING_REFRESH_COOLDOWN
                )
            ):
                bookings = merge_bookings(bookings, all_bookings())
                last_book_refresh = now
                known_notice_count = len(notices)

            rooms = get_rooms()

            # Notice-related moves have priority.
            if notices:
                rooms = move_notice_guests(
                    bookings,
                    rooms,
                    notices,
                    hotel_minutes=last_hotel_minutes,
                    move_targets=notice_move_targets
                )

            # Maintenance.
            dispatch_repairs(
                bookings,
                repair_requests,
                repair_sent,
                repair_retry=repair_retry,
                repair_state=repair_state
            )

            # Cleaning.
            clean_rooms(
                rooms,
                notices,
                cleaning_retry,
                hotel_minutes=last_hotel_minutes,
                pending=pending,
                bookings=bookings,
                cleaner_state=cleaner_state
            )

            # Guest check-in.
            rooms = assign_guests(
                pending,
                bookings,
                rooms,
                notices,
                assigned,
                assignment_targets,
                hotel_minutes=last_hotel_minutes
            )

            time.sleep(POLL_INTERVAL)

        except requests.HTTPError as exc:

            code = (
                exc.response.status_code
                if exc.response is not None
                else None
            )
            if code == 410:
                log.info("Hotel day finished (HTTP 410).")
                break

            log.warning("Temporary API failure: %s", exc)
            time.sleep(2)

        except requests.RequestException as exc:

            log.warning("Temporary API failure: %s", exc)
            time.sleep(2)

        except KeyboardInterrupt:

            log.info("Agent stopped manually.")
            break

        except Exception:

            log.exception("Unexpected error")
            time.sleep(2)


if __name__ == "__main__":
    main()