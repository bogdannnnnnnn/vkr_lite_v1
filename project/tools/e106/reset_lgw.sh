#!/bin/sh
# E15-LW-T1 only: physical Pi pin 16 / BCM23 -> E106 RESET.
# https://www.cdebyte.com/Uploadfiles/Files/2024-4-19/2024419953199792.pdf
# No GPIO power-enable or extra SX1261/DAC reset pins on this adapter.
set -eu
case "${1:-}" in
  start|stop)
    pinctrl set 23 op dl
    sleep 0.1
    pinctrl set 23 op dh
    sleep 0.1
    pinctrl set 23 op dl
    sleep 0.1
    ;;
  *) echo "Usage: $0 start|stop" >&2; exit 1 ;;
esac
