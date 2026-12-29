# Setting up airworthy for your airplane

This guide is for an owner setting up airworthy for the first time. It takes about 30 minutes, most of it entering when things were last done.

## What you need

- A computer that's always on and can run Docker: a home server, a NAS (Synology, Unraid), a Raspberry Pi 4/5, or the machine that runs Home Assistant.
- Your aircraft's logbooks, to fill in when each inspection, AD and component was last done.
- ForeFlight, if you want flights to come in automatically.

## 1. Start it

On the server, make a folder and put two files in it.

`docker-compose.yml`:

```yaml
services:
  airworthy:
    image: ghcr.io/austinbeam/airworthy:latest
    container_name: airworthy
    restart: unless-stopped
    ports:
      - "1200:1200"
    volumes:
      - ./data:/data
    env_file: .env
```

`.env` (copy `.env.example` from this repo and fill in what you want):

```sh
API_TOKEN=          # openssl rand -hex 32
TZ=America/Chicago  # your time zone
NOTIFY_EMAIL_TO=    # where reminders go, plus the SMTP_ settings
```

Then run:

```sh
docker compose up -d
```

Open `http://<server-address>:1200` in a browser.

## 2. Add your airplane

Enter the tail number, make and model, engine, home base, and the **current Hobbs and tach**.

The standard Part 91 items are added for you: annual, oil change, ELT inspection, ELT battery, transponder, pitot-static and registration.

## 3. Fill in your maintenance items

Open **Upkeep**. For each item, tap its name and fill in **Last done date** and, for hour-based items, **Last done hours**. Then:

- Fix any interval that doesn't match your airplane (oil change hours, for example).
- Add your **recurring ADs**, the **prop**, **magnetos**, **TBO**, **tires**, the **nav database**, and anything else your mechanic tracks. For the nav database, choose "GPS nav database" under "Or follow a published schedule": it then expires on the real cycle dates, whenever you load it. Use "Every N months/days/hours" for recurring items, or "fixed due date/hours" for one-offs.
- Set the meter to **tach** or **hobbs** to match how your logbooks track it.

Coming from **Flight Circle**? Skip most of this step. Export its reports into one folder and run:

```sh
docker compose run --rm -v /path/to/exports:/import airworthy python -m app.flightcircle /import --tail N12345
```

That brings over flights, oil, reminders, squawks and the current meters.

## 4. Get your flights in from ForeFlight

1. In ForeFlight, add a custom logbook field: type **Numeric**, named **Oil added (qt)**.
2. Fill in **Hobbs start/end** and **Tach start/end** on every entry for this airplane.
3. Now and then, export your logbook from ForeFlight on the web as CSV and upload it from **More > Flight log > Import a logbook file**. Re-uploading the same file is safe.

To skip step 3, set up the automatic sync (see "Automatic sync" in the README). The connector can't see ForeFlight's Hobbs and tach fields, so also type them in the remarks: `Tach 1503.2, Hobbs 2003.7, oil 1 qt`.

Flights in other aircraft in your logbook (rentals, clubs) are skipped automatically.

## 5. Optional extras

- **Use it from Claude** (log entries and check what's due from chat, and sync ForeFlight automatically): see "Use it from Claude" in the README.
- **Google Calendar**: planned flights and due dates, from **More > Calendar**. It needs the same tunnel as the Claude connector.
- **burnplan**: open a planned flight in it, and send the fuel used back. See the README.
- **Home Assistant** sensor and push reminders: see the README.
- **Email reminders**: fill in the SMTP_ settings in `.env`. Reminders go out once a day, only when something is due soon, overdue or has changed.

## 6. Add your logbooks

1. Tap **+ > Logbook page or document** and choose a scan, or photos of the pages.
2. Open **More > Aircraft and total times** and fill in the models, serial number and total times. That also sets which new ADs to watch for.
3. From then on, add a photo of the logbook entry when you sign something off, and the page is filed for you.

## Backups

A copy is made every night in `data/backups`. Point it at another drive too: see Backups in the README. **More > Backups** downloads everything as one zip.

## Updating

```sh
docker compose pull && docker compose up -d
```

Your data carries over. Pages show the new version on the next load.
