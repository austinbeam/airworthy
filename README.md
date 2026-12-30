# airworthy

A self-hosted tracker for a privately owned airplane: what's due, what's broken, how much oil it's using, and whether the VORs are legal for IFR. It replaces a Flight Circle subscription for a single owner, with no reservations.

**ForeFlight is the only place you enter flights.** airworthy picks up your logbook entries, including Hobbs, tach and oil added, and keeps everything else in step.

The first screen answers "can I go?": whether anything on record blocks a VFR or an IFR flight, what needs you now, and what's coming up along the tach. Tap **+** (**Log something** in the sidebar on a computer) to sign off maintenance, log a VOR check, add oil, or write a squawk. Every entry can be undone. It's a record keeper; the airworthiness decision stays with the pilot.

## What it tracks

- **Maintenance items**, due on calendar months, days, hours (tach or Hobbs), or a fixed date or hour, whichever comes first. Annual, oil change, ELT, ELT battery, transponder, pitot-static and registration are set up for you. Add ADs, the prop, magnetos, or anything else.
- **Sign-offs** with history. Signing off rolls the next due date and hours forward.
- **VOR checks** (14 CFR 91.171): method, error, who signed, flags out-of-limit checks, and counts down the 30 days.
- **Oil consumption**: tach hours per quart from one oil change or annual to the next, and a warning when the engine starts using more.
- **Forecasts**: hour-based items get an expected month from your past year of flying, and items that land close together are suggested as one shop visit.
- **Squawks**, including ones that ground the airplane.
- **Logbooks**: photograph or scan the maintenance logbooks, search every entry, and tie each one to the item, AD or squawk it covers. Each entry shows its title, system, parts with part numbers and test results, next to the original wording and the scanned page. A sign-off with a photo files the page for you.
- **Airworthiness directives**: your AD record with the reason each one does or doesn't apply, plus a weekly check of the Federal Register for new ones that mention your airplane, engine or prop.
- **Total time** on the airframe, engine and prop, carried forward by the tach or Hobbs.
- **Costs** per flight hour, with receipts, and what to have set aside for the next overhaul.
- **Shop packet**: one printable page with times, squawks, what's due, AD status and logbook references.
- **Flights and flight log** from ForeFlight, kept apart as they are there: Flights are plans, and the flight log is what was flown. Only the log counts, with its Hobbs and tach driving every hour-based item.
- **Reminders** once a day by email and/or Home Assistant, only when something is due soon, overdue or has changed (plus a Monday repeat).

## Run it

New owner? Follow **[SETUP.md](SETUP.md)**, a step-by-step guide.

```sh
git clone https://github.com/austinbeam/airworthy && cd airworthy
cp .env.example .env    # set API_TOKEN, and SMTP and/or HA_WEBHOOK_URL
docker compose up -d    # pulls ghcr.io/austinbeam/airworthy; use `build: .` in docker-compose.yml to build locally
```

Open `http://<server>:1200`, add the airplane with its current Hobbs and tach, then fill in when each item was last done.

Data lives in `./data`: `tracker.db` (SQLite) and `files/` (scans and photos).

### Backups

A copy of the database is made every night in `./data/backups`: 14 days, plus one a month for a year. That protects against mistakes, not a failed disk, so point it at another drive or a network share by adding to `docker-compose.yml`:

```yaml
    environment:
      BACKUP_DIR: /backups
    volumes:
      - ./data:/data
      - /path/on/another/drive:/backups
```

Scans are copied there too. **More > Backups** shows when the last one ran, and downloads everything as one zip with restore steps. To restore a nightly copy: stop airworthy, delete `tracker.db-wal` and `tracker.db-shm`, replace `tracker.db` with the copy, and start it again.

## Logbooks

**Logbook > Add pages** takes a PDF, or several photos at once (they become one file in the order chosen). HEIC photos aren't supported, so set the phone's camera to JPEG. Then either type entries in from each page, or ask Claude, through the connector below, to "read the next logbook page". It types in each entry, breaks it down into a title, system, work done, parts and test results, links it to the items it covers, and flags anything hard to read for you to check. Linking an entry never changes a due date by itself; when an entry is newer than the last sign-off, the app offers to use it.

A finished set can be loaded in one go: upload a `.zip` holding the scans and a `logbook.json` (format in `app/logbook.py`). It can also carry an AD record, total times and aircraft details. Loading it twice adds nothing, except a breakdown for entries that have none yet. For entries you typed in yourself, ask Claude to "break down my logbook entries", or fill in **Breakdown** when editing one. The original wording always stays as it was.

## Getting flights in from ForeFlight

### Set up ForeFlight once

1. In ForeFlight, add a **custom logbook field**: type Numeric, name **Oil added (qt)**. Any custom field with "oil" in its name is read as oil added.
2. Enter **Hobbs start/end** and **Tach start/end** on every entry for the airplane.

### Import a CSV

ForeFlight on the web: Logbook, then export as CSV. Upload it from **More > Flight log > Import a logbook file**. Re-importing is safe because flights are matched and updated, never duplicated. Flights in other aircraft (rentals, club planes) are skipped.

### Automatic sync

ForeFlight has no public API, so the automatic sync is a scheduled Claude task that reads ForeFlight through its connector and writes here through [airworthy's](#use-it-from-claude-connector). Once both connectors are on, ask Claude to run this every evening:

> Sync ForeFlight to airworthy: call start_foreflight_sync and follow its steps.

It brings over new logbook entries and every upcoming flight plan. Plans you change or delete in ForeFlight change or disappear here too.

Edits to logbook entries from the 90 days before the last sync come across too, including corrected readings and cleared fields. Readings you entered here stay unless you change them in ForeFlight. If you delete an entry, or move it to another aircraft, the flight isn't removed: the airplane may still have flown it. The first page asks you to keep it or remove it, and its hours count until you do.

**Tach and Hobbs.** The connector doesn't return ForeFlight's Hobbs and tach fields, so type the readings in the entry's remarks, for example `Tach 1503.2, Hobbs 2003.7, oil 1 qt`. If a flight comes over without a tach reading, the first page and the daily reminder ask for it, because hour-based items can't count that flight yet. Enter it with **+ > Tach or Hobbs reading**. Importing the CSV fills in the real fields.

Any other tool can post the same data with `Authorization: Bearer $API_TOKEN`: `POST /api/foreflight/entries` (`{"entries": [...]}`, plus `"complete_from": "2026-12-01"` if that's every entry since then), `POST /api/foreflight/planned` (`{"flights": [...], "complete_from": "2026-12-01T00:00:00Z"}`), or a CSV body to `/api/foreflight/csv`.

## Calendar

**More > Calendar** gives you a private address that Google Calendar, or any calendar app, can subscribe to. It has your planned flights with their times, route and fuel, marked "Flown" once the logbook entry arrives, and due dates as all-day events. You choose what's in it.

Google has to reach the address, so it needs the tunnel described below. Only the secret address answers there. Google decides how often to look, which can take up to a day, so a last-minute change may show up late.

## burnplan

[burnplan](https://github.com/austinbeam/burnplan) plans fuel tank switching. The two are linked both ways:

- An upcoming flight on the first page has a **Burnplan** button that opens it there with the route, time and fuel filled in.
- In burnplan, enter airworthy's address under Settings. A finished flight then has a **Send to airworthy** button that brings its gallons used here, onto the matching logbook flight. Your phone has to be able to open airworthy's pages, for example at home.

Set `BURNPLAN_URL` if you host your own copy of burnplan.

## Moving over from Flight Circle

Export everything from Flight Circle (Reports > Downloads, plus the Flights, Service Tracking and Maintenance Reminders reports) into one folder, then:

```sh
docker compose run --rm -v /path/to/exports:/import airworthy python -m app.flightcircle /import --tail N12345
```

It brings over flights with Hobbs and tach, oil added (from Service Tracking), maintenance reminders with their current due dates and hours, the last VOR check, squawks, and the current meters. Reservations, sales and payments aren't imported. Re-running it updates instead of duplicating.

Reminders keep Flight Circle's exact due dates and hours until you sign them off here. Known ones (annual, oil change, mags, plugs, recurring ADs, and so on) then roll forward on their regular interval. Check the intervals on the Upkeep page after importing. Items you've already signed off here are left alone. ForeFlight entries dated up to your last Flight Circle check-in are treated as already covered, so hours aren't counted twice.

## Use it from Claude (connector)

airworthy has an MCP endpoint at `/mcp`, so Claude can read status and make entries from any chat, including on your phone: "what's coming due?", "sign off the oil change at 3958.4", "log a VOR check at the VOT, +2°", "new squawk: nav light out", "the mechanic flew it around the patch today, tach 3959.1". The same connector lets a scheduled Claude task copy in new ForeFlight logbook entries and planned flights.

Tools: `get_status`, `sign_off_item`, `save_item`, `log_vor_check`, `add_squawk`, `close_squawk`, `log_oil`, `log_meters`, `add_flight`, `set_pilot`, `split_flight`, `list_pilots`, `recent_flights`, `search_logbook`, `next_unread_page`, `add_logbook_entries`, `break_down_entry`, `list_ads`, `answer_ad`, `log_expense`, `undo_last`, `start_foreflight_sync`, `import_foreflight_entries`, `save_planned_flights`.

Set up:

1. Put airworthy behind a **Cloudflare Tunnel** (or any HTTPS reverse proxy) with a public hostname, for example `airworthy.example.com`.
2. In `.env`, set `MCP_URL_SECRET` (`openssl rand -hex 24`) and `MCP_ALLOWED_HOSTS=airworthy.example.com`, then restart.
3. In Claude, go to **Settings > Connectors > Add custom connector**. Use the URL `https://airworthy.example.com/mcp/<MCP_URL_SECRET>/` with no authentication.
4. Recommended: add a Cloudflare WAF rule so only Anthropic's egress range `160.79.104.0/21` can reach `/mcp`, and only Anthropic or your own devices can reach `/api/foreflight/*`.

**The pages themselves have no sign-in.** Requests that arrive through Cloudflare, or on a host in `MCP_ALLOWED_HOSTS`, only reach `/mcp`, `/api/foreflight/*` and `/calendar/*`, which need the secret or token. With another reverse proxy, set `MCP_ALLOWED_HOSTS`, or limit the proxy to those paths. If a sign-in is in front, let `/calendar/*` through so Google can read it. To open the pages away from home, use a VPN such as Tailscale, or put a sign-in such as Cloudflare Access in front and then set `PUBLIC_UI=1`.

Anything with the secret URL can make entries, so treat it like a password. If it leaks, change `MCP_URL_SECRET` and update the connector. Claude Code and any client that can send a header can use `Authorization: Bearer $API_TOKEN` at `https://airworthy.example.com/mcp/` instead.

## Home Assistant

`GET /api/status` returns JSON for every aircraft: overall status, the VFR and IFR answers, Hobbs and tach, each item's due date, hours and status, VOR, oil trend and open squawks. It has no sign-in, so it only answers on your local network.

```yaml
rest:
  - resource: http://airworthy.local:1200/api/status
    scan_interval: 900
    sensor:
      - name: N12345 status
        value_template: "{{ value_json['N12345'].status }}"
        json_attributes_path: "$.N12345"
        json_attributes: [hours, vor, oil, open_squawks, items]
```

For push reminders, create an automation with a **Webhook** trigger, put its URL in `HA_WEBHOOK_URL`, and send `trigger.json.message` to your phone.

## Develop

```sh
pip install -r requirements-dev.txt
TRACKER_DB=./data/dev.db NOTIFY_DISABLED=1 uvicorn app.main:app --reload
pytest
```
