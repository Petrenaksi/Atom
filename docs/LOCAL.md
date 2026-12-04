# Running Atom on your Windows PC

Atom runs entirely on your own computer: no server, no hosting bill. It is **paper trading
only**: simulated money (€1,000) on live market data. No wallet, private key or real order
exists anywhere in the system.

## 1. One-time setup

1. Install **Python 3.12 or newer** from <https://www.python.org/downloads/windows/>.
   On the first installer screen tick **"Add python.exe to PATH"**.
2. Get the code. Either install Git for Windows and run
   `git clone -b claude/autonomous-crypto-trading-bot-ttx0ok https://github.com/Petrenaksi/Atom.git`,
   or on GitHub open that branch and choose **Code → Download ZIP**, then unzip it (for example to `C:\Atom`).

Nothing else is needed: no Docker, no database server.

## 2. Start

Double-click **`start_atom.bat`** in the Atom folder.

The first start takes a minute or two. It:

- creates a private Python environment in `.venv`;
- installs the dependencies;
- creates `.env` with a random dashboard password and a local database in `atom_data\`.

Later starts take a few seconds. When dependencies change after an update, they are
reinstalled automatically.

The dashboard opens in your browser at <http://127.0.0.1:8080>, already logged in. It is
only reachable from your own PC (it listens on 127.0.0.1). If you open it by hand, the
password is `ATOM_DASHBOARD_TOKEN` in `.env`.

Autonomous mode starts **OFF**. Turn it on in the dashboard when you want the system to take
paper entries by itself. To start with it on, run `start_atom.bat --autonomous`.

Other options, all passed through to the launcher:

| Command | What it does |
|---|---|
| `start_atom.bat --port 8090` | Use another port if 8080 is taken |
| `start_atom.bat --no-browser` | Don't open the browser |
| `.venv\Scripts\python.exe -m atomtrader.local status` | Is it running? Last heartbeat, equity, controls |

## 3. Stop

- **Normal stop:** in the Atom window press **Ctrl+C**. The engine finishes the order it is
  handling (if any), saves its state and exits. This takes about a second.
- **Emergency stop:** use the dashboard's *Emergency stop* button. It blocks all new entries
  until you clear it. The engine keeps running so it can still watch and close positions.

Closing the window also stops Atom. Ctrl+C is preferred because it is the path that is
tested to shut down cleanly. Either way, state is stored in the database, so the next start
picks up exactly where you left off: open positions, controls, daily loss counters and
pending dashboard commands.

## 4. Things that are different on a PC (read this)

**Your PC must be awake for stops and exits to be watched.** While the PC sleeps,
hibernates or is off, nothing is scanned and no stop-loss is checked. In paper mode the cost
is only realism, but it matters for judging the 14-day trial. Recommendations:

- *Settings → System → Power & battery → Screen and sleep*: set
  **"When plugged in, put my device to sleep after" = Never**. The screen may turn off.
- Laptops: keep it plugged in, and set *Control Panel → Power Options → Choose what closing
  the lid does → When plugged in = Do nothing*.
- Windows Update can restart the PC at night. Set active hours (*Settings → Windows Update →
  Advanced options → Active hours*) or pause updates during the trial.

**Downtime is reported, not hidden.** On every start the engine compares the time against
its last saved heartbeat. A gap longer than 5 minutes is recorded as a `downtime` event,
shown as a warning, and listed in the daily report's anomalies. Positions that were open
during a gap are re-checked against a fresh quote straight away. A stop that was crossed
while the PC was off closes at the *current* price, not at the stop price. This is exactly
what would happen to a real position.

**Your home internet connection is the data connection.** The free market-data providers
rate-limit per IP address. If several devices in your home hammer the same sites (unlikely),
Atom slows down rather than fails. Data errors are logged and shown, never invented.

## 5. Start automatically when you log in (optional)

1. Press **Win+R**, type `taskschd.msc`, then choose **Create Task…**.
2. *General:* name it "Atom". Leave "Run only when user is logged on" selected.
3. *Triggers:* **New… → At log on**.
4. *Actions:* **New… → Start a program**.
   - Program: `C:\Atom\start_atom.bat` (your folder).
   - Start in: `C:\Atom`.
5. *Conditions:* untick **"Start the task only if the computer is on AC power"**.
6. *Settings:* untick **"Stop the task if it runs longer than…"**.

Only one engine can run against the database at a time: a second start is refused with
"another engine is already running", so a double start cannot double-trade.

## 6. Files

| Path | Contents |
|---|---|
| `.env` | Settings and your dashboard password. Never shared, never committed. |
| `atom_data\atom.db` | Everything Atom knows: ledger, positions, decisions, recorded market data |
| `atom_data\logs\engine.log` | Engine log (JSON lines; secrets are redacted) |
| `atom_data\logs\dashboard.log` | Dashboard log |

**Back up** by stopping Atom (Ctrl+C) and copying `atom_data\atom.db` somewhere safe. Copy
the `atom.db-wal` file too if it exists. **Disk use** is about 100 MB per day of recorded
market data, roughly 3 GB per month.

## 7. Updating

Stop Atom, then either run `git pull` in the folder or download the ZIP again and copy it over the old
folder. Keep your `.env` and `atom_data\` when you do. Start `start_atom.bat`: dependencies
update automatically.

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| "Python 3.12 or newer is required" | Install Python (step 1) with "Add to PATH" ticked, then open a new window |
| Dashboard did not answer | Port 8080 may be taken: `start_atom.bat --port 8090`. Details are in `atom_data\logs\dashboard.log` |
| "another engine is already running" | Atom is already open in another window, or started by Task Scheduler |
| "engine crashed N times … not restarting" | Read the end of `atom_data\logs\engine.log` |
| Windows Defender SmartScreen warns about the .bat | It is a plain text file. Open it in Notepad to read exactly what it does |
| Connectivity problems | `.venv\Scripts\python.exe -m atomtrader.diagnostics.connectivity` prints the endpoint matrix |

## Costs

Running on your PC there is no hosting cost. The marginal electricity for a PC left on
around the clock is roughly 30–80 W, which is about €5–15 per month at typical Spanish
tariffs, and less if the PC was on anyway. All data sources used are free and keyless.
