#!/data/data/com.termux/files/usr/bin/bash
# Pair this phone for Lumi over wireless debugging. No root. Re-run when the port changes.
set -e
cd "$(dirname "$0")"
pkg install -y android-tools

cat <<'EOF'

Samsung Galaxy Z Fold 3 (or any Android phone), no root:

1. Settings > About phone > Software information > tap Build number 7 times.
2. Settings > Developer options > turn Wireless debugging ON.
   The phone must be on Wi-Fi. Wireless debugging turns off on mobile data.
3. Tap "Pair device with pairing code". Leave that popup open.
4. Split the screen: Termux on one half, the pairing popup on the other.
5. You will type two different ports:
   - Pairing port and 6-digit code, from the popup (used once, with `adb pair`).
   - Connect port, the port shown on the main Wireless debugging page
     (not the popup). That port changes after a reboot or a Wi-Fi change.
     Re-run this script when Lumi says the phone is not connected.

EOF

if [ -n "${ADB_PAIR_PORT:-}" ] && [ -n "${ADB_PAIR_CODE:-}" ]; then
  pport="$ADB_PAIR_PORT"
  pcode="$ADB_PAIR_CODE"
else
  printf "Pairing port: "
  read -r pport
  printf "Pairing code: "
  read -r pcode
fi
adb pair "localhost:${pport}" "${pcode}"

if [ -z "${ADB_CONNECT_PORT:-}" ]; then
  printf "Wireless debugging connect port: "
  read -r ADB_CONNECT_PORT
fi
adb connect "localhost:${ADB_CONNECT_PORT}"

touch .env
if grep -q '^ADB_PORT=' .env; then
  sed -i "s/^ADB_PORT=.*/ADB_PORT=${ADB_CONNECT_PORT}/" .env
else
  printf '\nADB_PORT=%s\n' "$ADB_CONNECT_PORT" >> .env
fi
grep -q '^ADB_HOST=' .env || echo "ADB_HOST=127.0.0.1" >> .env
echo
adb devices
echo "Saved ADB_PORT=${ADB_CONNECT_PORT}. If a later command says not connected, re-run ./setup-phone-access.sh."
