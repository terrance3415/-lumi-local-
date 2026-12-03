#!/usr/bin/env python3
"""Print Tuya / Nest / Home Assistant devices for smarthome_devices.json.

Pass --secrets to include Tuya local_key values returned by the cloud API.
Those keys stay in this terminal; Lumi never puts them in a model prompt.
"""
import json
import sys

import smarthome

if __name__ == "__main__":
    print(json.dumps(smarthome.discover(include_secrets="--secrets" in sys.argv), indent=2))
