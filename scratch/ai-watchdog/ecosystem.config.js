// Configurație PM2 pentru Watchdog și Dashboard.
// Fără secrete aici: token-ul Telegram și cheia AI rămân unde sunt acum (notifier.py / ai_analyzer.py / .env).
// Pornire: cd /opt/ideeata_monitor/ai-watchdog && pm2 start ecosystem.config.js && pm2 save
module.exports = {
  apps: [
    {
      name: "Watchdog",
      script: "monitor.py",
      interpreter: "python3",
      interpreter_args: "-u",
      cwd: __dirname,
      autorestart: true,
      restart_delay: 10000,
      env: {
        PYTHONUNBUFFERED: "1",
        PYTHONIOENCODING: "utf-8",
        WATCHDOG_FAIL_THRESHOLD: "3",
        WATCHDOG_RECHECK_INTERVAL: "15",
        WATCHDOG_AGENTIC_LOOP: "1",
        WATCHDOG_AGENTIC_COOLDOWN: "3600",
        PM2_APP_NAME: "ideeata",
        IDEEATA_APP_DIR: "/root/IdeeaTa.ai",
      },
    },
    {
      name: "Dashboard",
      script: "dashboard.py",
      interpreter: "python3",
      interpreter_args: "-u",
      cwd: __dirname,
      autorestart: true,
      env: {
        PYTHONUNBUFFERED: "1",
        PYTHONIOENCODING: "utf-8",
        DASHBOARD_HOST: "127.0.0.1",
        DASHBOARD_PORT: "5000",
      },
    },
  ],
};
