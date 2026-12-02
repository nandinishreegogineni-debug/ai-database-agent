# Running the AI DB Tuning Agent on Windows

Everything runs as normal Windows programs (plus, optionally, WSL for the database):

```
 Browser ──► http://localhost:8000 ──► agent (Python, runs on Windows)
                                          ├──► PostgreSQL  (option A: inside WSL Ubuntu  |  option B: Windows install)
                                          ├──► Ollama app on Windows (localhost:11434)   ← primary AI
                                          └──► Google Gemini API                         ← fallback AI
```

All commands go in **PowerShell**, opened **in the project folder** (e.g. `cd $HOME\db-tuning-agent`).
Scripts are started with `powershell -ExecutionPolicy Bypass -File ...`. That runs them without changing
your system's script policy.

---

## Step 1 – Choose how to run PostgreSQL

| | **Option A: PostgreSQL inside WSL** (recommended) | **Option B: PostgreSQL installed on Windows** |
|---|---|---|
| What it is | WSL = Windows' built-in Linux. PostgreSQL runs in Ubuntu there. | The normal PostgreSQL Windows installer. |
| Index advice | **Verified** with HypoPG (hypothetical indexes) | **Heuristic only**: HypoPG has no ready-made Windows build |
| Everything else | All features | All features (workload, health, rewrites, chat, ...) |
| Setup effort | One script (installs everything in Ubuntu) | Installer, then one script |

### Option A – PostgreSQL inside WSL (recommended)

1. **Install WSL + Ubuntu** (skip if you already have Ubuntu in WSL). Open PowerShell **as Administrator**:
   ```powershell
   wsl --install -d Ubuntu
   ```
   Restart Windows. Then open **Ubuntu** from the Start menu once and create a Linux username and password
   (any; you won't need them for this setup).
2. **Run the database setup** (normal PowerShell, in the project folder):
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\setup_wsl.ps1
   ```
   This installs PostgreSQL, HypoPG and pg_stat_statements in Ubuntu and loads the sample database (about 1M
   orders, 3–5 minutes). It also creates the read-only `ai_agent_ro` user and writes the connection and
   **random passwords** into `.env`.
   If a Windows PostgreSQL already uses port 5432, add `-Port 5433`.

### Option B – PostgreSQL directly on Windows

1. **Install PostgreSQL 18** with the installer wizard and **write down the password** you choose for the `postgres` user:
   ```powershell
   winget install PostgreSQL.PostgreSQL.18 --interactive
   ```
   (or download the installer from https://www.postgresql.org/download/windows/).
2. **Run the database setup** (it asks for that `postgres` password):
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\setup_windows_postgres.ps1
   ```
   It loads the sample data, creates the read-only user, enables pg_stat_statements and writes `.env`.
   If it says the service needs a restart, open PowerShell **as Administrator** and run the
   `Restart-Service postgresql-x64-18` command it prints (or restart Windows).

## Step 2 – Install the agent (Python)

You need Python 3.10 or newer. Your Anaconda Python works. If you have none: `winget install Python.Python.3.12`.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
```
This creates a private environment in `.venv` (your other Python projects are not touched) and installs the packages.
To use a specific Python, e.g. Anaconda:
`... install_windows.ps1 -Python "$HOME\anaconda3\python.exe"`.

## Step 3 – Ollama and Gemini settings

1. Ollama (you have 0.40.19): make sure the app is running and you have a tool-capable model:
   ```powershell
   ollama list
   ollama pull qwen3:8b        # if you don't have a suitable model yet (~5 GB)
   ```
2. Get a Gemini key at https://aistudio.google.com/apikey.
3. Edit the settings file:
   ```powershell
   notepad .env
   ```
   Set at least:
   ```
   GEMINI_API_KEY=<your Gemini key>
   BOOTSTRAP_ADMIN_PASSWORD=<web login password, 10+ characters>
   APP_SECRET_KEY=<any long random text>
   ```
   Optional: `OLLAMA_MODEL=qwen3:8b` (default `auto` picks the best installed model).
   `DATABASE_URL` was already filled in by Step 1. Keep `.env` private.

## Step 4 – Check

```powershell
.venv\Scripts\python cli.py check        # database: must show "ok": true  (read-only verified)
.venv\Scripts\python cli.py llm-check    # AI: [ OK ] ollama ... / [ OK ] gemini ...
```
With option A, if `check` cannot connect, start the database first:
`wsl -d Ubuntu -u root service postgresql start` (the start script does this for you).

## Step 5 – Start

Double-click **`start_agent.bat`** in the project folder, or run:
```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_windows.ps1
```
It starts PostgreSQL in WSL (option A), checks that Ollama is running, starts the agent and opens
**http://localhost:8000**. Log in with **`lead`** and your `BOOTSTRAP_ADMIN_PASSWORD`.
Stop with **Ctrl+C** (or close the window).

## Optional

**Fill the Workload tab** by generating 60 seconds of application traffic (admin connection):
```powershell
# option A: the admin password is POSTGRES_ADMIN_PASSWORD in .env
.venv\Scripts\python scripts\simulate_workload.py --dsn postgresql://postgres:<POSTGRES_ADMIN_PASSWORD>@localhost:5432/shopdb --seconds 60
# option B: use the postgres password you chose in the installer
```

**Add users** (only users you create can log in):
```powershell
.venv\Scripts\python cli.py adduser asha --role analyst
.venv\Scripts\python cli.py adduser ravi --role dba
```

**Rebuild the sample database**: rerun the Step 1 setup script with `-Reset`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `running scripts is disabled on this system` | Start scripts exactly as shown: `powershell -ExecutionPolicy Bypass -File scripts\...` (or use `start_agent.bat`). |
| `setup_wsl.ps1`: *No Ubuntu found* / *Could not start* | `wsl --install -d Ubuntu` as Administrator, restart, open Ubuntu once from the Start menu, rerun. |
| WSL install errors about virtualization | Enable virtualization (Intel VT-x / AMD-V) in BIOS; run `wsl --update` as Administrator. |
| `check`: connection refused (option A) | `wsl -d Ubuntu -u root service postgresql start`. If Windows still can't reach it: `wsl --shutdown`, then start again. On Windows 11 you can also create `%UserProfile%\.wslconfig` containing `[wsl2]` and `networkingMode=mirrored` on the next line, then `wsl --shutdown`. |
| Port 5432 already in use | Option A: rerun `setup_wsl.ps1 -Port 5433` (updates `.env`). Option B: use the port you chose in the installer: `setup_windows_postgres.ps1 -Port <port>`. |
| `check` says the role is NOT read-only | `DATABASE_URL` points at a superuser. It must use `ai_agent_ro` (the setup scripts write this for you). |
| Workload tab: *pg_stat_statements is installed but not active* | Option B: restart the PostgreSQL service as Administrator (`Restart-Service postgresql-x64-18`). |
| Index advice says *heuristic, not verified* | Expected with option B (no HypoPG on Windows). Use option A for verified advice. |
| `llm-check`: Ollama not reachable | Start the Ollama app; test http://localhost:11434 in a browser (should say *Ollama is running*). |
| `llm-check`: Ollama model not installed | `ollama pull qwen3:8b` or set `OLLAMA_MODEL=auto`. |
| Ollama answers are slow | Smaller model, `OLLAMA_NUM_CTX=8192`, `OLLAMA_THINK=false`, or choose **Gemini** in the model picker. |
| Gemini: `API key not valid` / `429` | Re-copy the key into `.env` (no quotes or spaces) and restart the agent. 429 = free-tier rate limit; wait or use Ollama. |
| Web login fails | `.venv\Scripts\python cli.py adduser lead --role dba` (sets a new password). |
| `pip install` fails | Check your internet/proxy, then rerun `install_windows.ps1`. |
