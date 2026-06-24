#!/bin/bash
# Setup script for boxing auto-signup
set -e

echo "=== Boxing Auto-Signup Setup ==="

# Install playwright
pip3 install --user playwright
python3 -m playwright install chromium

# Create debug dir
mkdir -p ~/.boxing-signup/debug

echo ""
echo "=== Setup complete ==="
echo ""
echo "=== Workflow ==="
echo ""
echo "ON YOUR LAPTOP:"
echo "  1. pip3 install playwright && python3 -m playwright install chromium"
echo "  2. python3 boxing_signup.py --login          # SSO in browser"
echo "  3. python3 boxing_signup.py --export-cookies  # saves cookies.json"
echo "  4. scp ~/.boxing-signup/cookies.json devserver:/data/users/anmolmohanty/boxing-signup/"
echo ""
echo "ON DEVSERVER:"
echo "  5. python3 boxing_signup.py --import-cookies cookies.json"
echo "  6. python3 boxing_signup.py --discover       # inspect page structure"
echo "  7. python3 boxing_signup.py --signup          # test run"
echo ""
echo "=== Cron (devserver) ==="
echo "# Run every Wednesday at 4:59 PM PT (signup opens 2 weeks before class)"
echo "# Adjust time based on when signups actually open"
echo '59 16 * * 3 cd /data/users/anmolmohanty/boxing-signup && python3 boxing_signup.py --signup >> ~/.boxing-signup/debug/cron.log 2>&1'
