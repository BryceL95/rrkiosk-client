# rrkiosk-client install snippet. Source it from a kiosk's install.sh:
#
#   TARGET_USER=...; PROJECT_DIR=...
#   source "$PROJECT_DIR/rrkiosk/install/setup.sh"
#
# Creates the token folder and installs the `rrkiosk` command.

: "${TARGET_USER:?TARGET_USER must be set before sourcing rrkiosk/install/setup.sh}"
: "${PROJECT_DIR:?PROJECT_DIR must be set before sourcing rrkiosk/install/setup.sh}"

echo "=============================="
echo "rrkiosk: token folder and pairing command"
echo "=============================="

sudo install -d -m 700 -o "$TARGET_USER" /etc/rrkiosk
echo "Token folder: /etc/rrkiosk (owner $TARGET_USER, mode 700)"

sudo tee /usr/local/bin/rrkiosk > /dev/null <<EOF
#!/bin/sh
# Installed by rrkiosk-client. Runs the shared kiosk client for $PROJECT_DIR.
cd "$PROJECT_DIR" || exit 1
exec "$PROJECT_DIR/venv/bin/python" -m rrkiosk "\$@"
EOF
sudo chmod 755 /usr/local/bin/rrkiosk
echo "Installed /usr/local/bin/rrkiosk (rrkiosk pair | status | unpair)"

echo ""
echo "After the reboot, pair this device at rrdev.brycelongacre.com/kiosk"
echo "-> Add device, using the code shown on screen or by: rrkiosk pair"
