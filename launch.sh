#!/usr/bin/env bash


# Hide mouse cursor immediately
unclutter -idle 0 &

# Disable all X11 screen blanking / DPMS
xset s off
xset s noblank
xset -dpms

# Wayfire / labwc (Bookworm Wayland) — belt-and-suspenders
if command -v wlr-randr &>/dev/null; then
    wlr-randr --output HDMI-A-1 --on 2>/dev/null || true
fi

# Launch weather station
cd "/home/pi/weather-station"

# get latest
git pull origin train-station

if [ ! -f .marc-venv/.requirements-installed ]; then
    if { /usr/bin/python3 -m venv --system-site-packages .marc-venv &&
         .marc-venv/bin/python -m pip install -r requirements-marc.txt; } \
         >> /home/pi/weather_station_install.log 2>&1; then
        touch .marc-venv/.requirements-installed
    fi
fi

if [ -f .marc-venv/.requirements-installed ] && [ -x .marc-venv/bin/python ]; then
    exec .marc-venv/bin/python -u "/home/pi/weather-station/weather_station.py" > "/home/pi/weather_station.log" 2>&1
fi

exec /usr/bin/python3 -u "/home/pi/weather-station/weather_station.py" > "/home/pi/weather_station.log" 2>&1
