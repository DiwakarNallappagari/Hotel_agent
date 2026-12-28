# Autonomous Hotel Agent

A local Python agent for the hotel simulation. It polls the event stream, selects suitable clean rooms, dispatches cleaning and repairs, classifies messages and escalates safety/refund requests. It automatically handles clear room notices, including room ranges, floors, and vertical room stacks; ambiguous notices are surfaced for operator review.

## Windows setup
Open this folder in VS Code and open a PowerShell terminal:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
```

Replace the placeholder with your assessment key, save, and close Notepad. Start a practice day on the assessment page, then immediately run:

```powershell
.\.venv\Scripts\python.exe hotel_agent.py
```

Monitor the console and hotel.log. Ctrl+C stops the agent. After the practice day, check its score and review any notices before starting the final run. The bookings report may be stale, so the agent avoids reassigning a booking that already has a room.

Run the local regression tests with:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

## Design
- Event cursor for incremental polling; room state refreshed before assignment.
- A cross-process lock prevents two local agent instances from processing the same events and moving the same guest.
- Assignment retries keep the original room after an uncertain API timeout, preventing accidental moves when the server completed a timed-out request.
- Booking snapshots are refreshed less frequently and fill missing event data without overwriting newer values.
- Room suitability uses room type, accessibility, party-size cues and relative floor requests such as "top half of the building."
- Messages classified by keyword; safety replies and related repairs are prioritized, and refund and safety requests are escalated.
- Event timestamps are logged so response and arrival deadlines can be checked against action times.
- Cleaning and repair requests dispatched via the API; server determines resource availability.
- Clear notices naming rooms or floor restrictions that must be empty and clean cause occupants to be moved once and those rooms to be reserved. This includes explicitly named vertical room stacks and relative constraints such as "above that floor." After a temporary notice expires, a guest returns only when an upcoming arrival has no other suitable room and the original room is available and still suits the guest; ambiguous notices remain visible for manual review.
- No hosting or paid AI service required.

Never commit `.env`, logs or `.venv` to GitHub. `.gitignore` excludes them.
