# Current sensor (CT clamp)

Optional. A clamp-on current transformer (CT) around one element wire shows
whether the kiln is really switched on.

When a firing starts, the elements are switched on for just under a second.
If no current flows:

- you get the **Kiln is not switched on** alert, and a red bar on every tab
- the firing waits: elements off, schedule held
- switch the kiln on and press **Check again**, or press **Fire anyway** to
  skip the check for this firing. **Stop** works as always

The same check runs

- when you schedule a firing for later (if the kiln is idle), while you are
  still there to switch it on. It only warns; the firing checks again, and
  waits if it has to, when it starts
- before an autotune, which then doesn't start

It does not run when a firing resumes after a restart or power cut, so a
firing is never held halfway. If the sensor can't be read (unplugged, wrong
address), you get the **Current sensor not working** alert and the firing
goes ahead. It only checks at the start: a kiln that loses power later is
caught by `stall_minutes`.

## Parts

* **CT:** a YHDC **SCT-013** (blue, with a 3.5 mm plug), or similar. Read the
  model on the clamp:
  * **SCT-013-030 / -050 / ...** ("30A/1V") have a built-in burden resistor and
    output a voltage. Calibration = amps per volt: 30 for the -030, 50 for the -050.
    Pick one rated above your kiln current (a 9.5 kW kiln on 240 V draws about 40 A,
    so use the -050 or larger).
  * **SCT-013-000** ("100A:50mA") outputs a current. Put a **33 Ω** resistor
    across its two leads. Calibration = 2000 / 33 = **60.6**.
* **ADS1115** 16-bit ADC breakout (I2C).
* 2 × 10 kΩ resistors and a 10 µF capacitor for the bias voltage.
* A 3.5 mm socket, or cut the plug off. Tip and sleeve are the two leads.

## Wiring

```
ADS1115            Pi
VDD   ──────────── pin 1  (3.3V)
GND   ──────────── pin 6  (GND)
SCL   ──────────── pin 5  (BCM3 / SCL)
SDA   ──────────── pin 3  (BCM2 / SDA)
ADDR  ──────────── GND    (I2C address 0x48)

CT 3.5mm plug
  tip    ───────── A0
  sleeve ───────── A1 ──┬── 10kΩ ── 3.3V
                        ├── 10kΩ ── GND        (holds A1 at 1.65 V)
                        └── 10µF ── GND
  SCT-013-000 only: 33Ω across tip and sleeve
```

The ADS1115 can't measure below 0 V, and the CT output swings both ways.
Holding the other CT lead at 1.65 V keeps the signal inside the range, and
the controller measures A0 − A1. Switch I2C on with
`sudo raspi-config` (Interface Options). These
pins are not the usual thermocouple or SSR pins; check `config.py`.

**Clamp the CT around one wire only**, on the element side of the SSR. A whole
power cord reads zero because its two wires carry equal and opposite current.

## Setting up

1. Check that the Pi sees the ADC: `i2cdetect -y 1` over SSH shows `48`.
2. **Config** tab, the ColumbiaGadgetWorks block at the end: set
   `ct_amps_per_volt` for your CT. Leave `ct_sensor = None` for now.
3. Over SSH, run `venv/bin/python tools/test-current-sensor.py`. It prints
   the amps once a second. With the elements off it should be close to 0. Start
   a short test firing: while the elements are on it should be close to the
   kiln's current (kW × 1000 / volts). If you have a clamp meter, adjust
   `ct_amps_per_volt` until the two agree.
4. Set `ct_on_threshold` well above the off reading and well below the on
   reading. 2 A suits most kilns.
5. Set `ct_sensor = "ads1115"` and save.
6. Test it: switch the kiln off at its power switch and start a firing. The
   red bar should appear within a few seconds. Switch the kiln on and press
   **Check again**.
