name: TW Stock Warrant Alert

on:
  schedule:
    - cron: "15 1 * * 1-5"      # 台灣時間 09:15
    - cron: "30 3 * * 1-5"      # 台灣時間 11:30
    - cron: "05 5 * * 1-5"      # 台灣時間 13:05
    - cron: "0 6 * * 1-5"       # 台灣時間 14:00
    - cron: "05 1,2,3,4,5 * * 1-5" # 台灣時間 09:05~13:05 每小時（盤中 5MA / 上布林追蹤）
  workflow_dispatch:
    inputs:
      slot_override:
        description: "手動測試時段（留空則依時間自動判斷）"
        required: false
        default: "手動測試"
      ma5_hourly_mode:
        description: "是否以每小時冷卻模式執行（1 或 0）"
        required: false
        default: "0"

permissions:
  contents: write

concurrency:
  group: tw-stock-alert
  cancel-in-progress: false

jobs:
  alert:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Run stock alert
        env:
          TG_BOT_TOKEN: ${{ secrets.TG_BOT_TOKEN }}
          TG_CHAT_ID: ${{ secrets.TG_CHAT_ID }}
          SLOT_OVERRIDE: ${{ inputs.slot_override }}
        run: |
          UTC_HM=$(date -u +%H:%M)
          if [ "${{ github.event_name }}" = "schedule" ] && [[ "$UTC_HM" =~ ^(01:05|02:05|03:05|04:05|05:05)$ ]]; then
            export MA5_HOURLY_MODE=1
          elif [ "${{ github.event_name }}" = "workflow_dispatch" ] && [ "${{ inputs.ma5_hourly_mode }}" = "1" ]; then
            export MA5_HOURLY_MODE=1
          else
            export MA5_HOURLY_MODE=0
          fi
          python scripts/cloud_alert.py

      - name: Commit alert cooldown state
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add -A state/alert_cooldown.json state/ma5_cooldown.json 2>/dev/null || true
          if ! git diff --staged --quiet; then
            git commit -m "chore: update 5MA and upper Boll cooldown state"
            git pull --rebase --autostash origin HEAD || true
            git push
          fi
