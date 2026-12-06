name: tg-backup

on:
  workflow_dispatch:          # manual start button
  schedule:
    - cron: "0 */6 * * *"     # restart every 6 hours (a job can run at most ~6h)

concurrency:
  group: tg-backup            # never two runs at once (same session twice = AuthKeyDuplicated)
  cancel-in-progress: false

jobs:
  run:
    runs-on: ubuntu-latest
    timeout-minutes: 355
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Install
        run: pip install telethon

      - name: Run backup (auto-restarts if it crashes)
        env:
          API_ID: ${{ secrets.API_ID }}
          API_HASH: ${{ secrets.API_HASH }}
          SESSION: ${{ secrets.SESSION }}
          CHANNEL: ${{ secrets.CHANNEL }}
          TARGET: ${{ secrets.TARGET }}
        run: |
          while true; do
            python -u backup.py || true
            echo "script stopped, restarting in 3s"
            sleep 3
          done
