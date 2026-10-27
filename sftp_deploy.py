import paramiko
import os
import time

hostname = "178.104.133.250"
username = "root"
key_path = os.path.expanduser("~/.ssh/agent_trading_deploy_key")
remote_dir = "/var/www/agent_trading/app"

files_to_upload = [
    "app.py",
    "src/order_guardrails.py",
    "src/risk_manager.py",
    "SYSTEM_PROMPT.md",
    "SYSTEM_PROMPT_SCALE.md",
    "SYSTEM_PROMPT_SNIPER.md",
    "Dockerfile",
    "docker-compose.yml",
    "requirements.txt",
    "robot_worker.py",
    "CHANGELOG.md",
    "Caddyfile",
]

# We need all src files
for root, dirs, files in os.walk("src"):
    for file in files:
        if file.endswith(".py"):
            files_to_upload.append(os.path.join(root, file))

# We need templates
for root, dirs, files in os.walk("templates"):
    for file in files:
        if file.endswith(".html"):
            files_to_upload.append(os.path.join(root, file))

# We need static files
for root, dirs, files in os.walk("static"):
    for file in files:
        files_to_upload.append(os.path.join(root, file))

# We need historique files
if os.path.exists("historique"):
    for root, dirs, files in os.walk("historique"):
        parts = [p.lower() for p in root.split(os.sep)]
        if "old" in parts:
            continue
        for file in files:
            if file.endswith(".xlsx") and not file.startswith("~$") and not file.startswith("."):
                files_to_upload.append(os.path.join(root, file))

def sftp_mkdir_p(sftp, remote_directory):
    dirs = []
    dir_path = remote_directory.rstrip("/")
    while len(dir_path) > 1:
        try:
            sftp.stat(dir_path)
            break
        except IOError:
            dirs.append(dir_path)
            dir_path = os.path.dirname(dir_path)
    while dirs:
        d = dirs.pop()
        try:
            sftp.mkdir(d)
        except IOError:
            pass

client = paramiko.SSHClient()
client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
try:
    client.connect(hostname, username=username, key_filename=key_path)
    sftp = client.open_sftp()

    for f in files_to_upload:
        local_path = os.path.join(os.getcwd(), f)
        remote_path = f"{remote_dir}/{f}"
        print(f"Uploading {local_path} to {remote_path}")
        sftp_mkdir_p(sftp, os.path.dirname(remote_path))
        sftp.put(local_path, remote_path)

    sftp.close()
    print("Upload complete. Rebuilding docker containers...")

    commands = [
        # Stop and disable old systemd services
        "systemctl stop agent_trading.service agent_robot.service || true",
        "systemctl disable agent_trading.service agent_robot.service || true",
        # Ensure DB_PASSWORD is in .env
        f"grep -q '^DB_PASSWORD=' {remote_dir}/.env || echo 'DB_PASSWORD='$(openssl rand -hex 16) >> {remote_dir}/.env",
        # Stop existing old postgres container if it exists
        "docker stop trading_postgres || true",
        "docker rm trading_postgres || true",
        # Start the new docker-compose stack
        f"cd {remote_dir} && docker compose build",
        f"cd {remote_dir} && docker compose up -d",
        # Sleep a few seconds for API container to boot
        "sleep 5",
        # Trigger XTB history import directly inside API container
        "docker exec agent_trading_api python3 -c \"import requests; r = requests.post('http://127.0.0.1:5000/api/portfolio/import_all_history'); print('XTB Import Response:', r.status_code, r.text)\"",
        # Trigger Trading 212 history sync with FIFO
        "docker exec agent_trading_api python3 -c \"import requests; r = requests.post('http://127.0.0.1:5000/api/trading212/sync_history'); print('T212 Sync Response:', r.status_code, r.text)\"",
        # Query database to verify journal status
        "docker exec agent_trading_db psql -U agent_trading_user -d agent_trading -c \"SELECT broker, currency, COUNT(*), ROUND(SUM(pnl)::numeric, 2) as total_pnl, ROUND(AVG(days_held)::numeric, 1) as avg_days_held FROM public.trade_journal GROUP BY broker, currency ORDER BY broker, currency;\"",
    ]
    for cmd in commands:
        print(f"Running: {cmd}")
        stdin, stdout, stderr = client.exec_command(cmd)
        exit_status = stdout.channel.recv_exit_status()
        print("STDOUT:", stdout.read().decode())
        print("STDERR:", stderr.read().decode())

except Exception as e:
    print(f"Error: {e}")
finally:
    client.close()
