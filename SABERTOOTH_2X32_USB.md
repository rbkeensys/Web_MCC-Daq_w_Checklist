# Sabertooth 2x32 over USB — notes for the MCC app (MOD Drv "Brushed")

Dimension Engineering Sabertooth 2x32, dual brushed DC driver. Bench-verified
2026-11-30 on COM8 (USB VID:PID 268B:0201, a CDC serial device; the baud rate is
ignored). Driver: `server/brushed_driver.py`. These are working notes in our own
words; the manufacturer's manual is the reference.

## DIP switches

ON = toward the side marked ON on the switch body. Switches 1 and 2 pick the
control mode; 4, 5 and 6 mean different things in each mode.

| Mode | 1 | 2 | 4 | 5 | 6 |
|---|---|---|---|---|---|
| Analog | ON | ON | ON mixed / OFF independent | ON linear / OFF exponential | ON bi-direction / OFF one direction |
| R/C | OFF | ON | ON mixed / OFF independent | ON linear / OFF exponential | ON transmitter / OFF microcontroller |
| Serial (TTL on S1) | OFF | OFF | ON packet + plain text / OFF legacy simplified | ON address 128 / OFF 129 | ON no e-stop / OFF e-stop |
| **USB** | **ON** | **OFF** | **ON USB** / OFF User mode | **ON USB commands** / OFF serial converter | ON no e-stop / OFF e-stop |

Switch 3: OFF = battery, ON = power supply (use ON on a bench supply so the
driver does not push regenerated energy back into it).

**Working setting for the app: 1 ON, 2 OFF, 3 ON, 4 ON, 5 ON, 6 ON.**

With switch 6 OFF in Serial or USB mode the emergency stops are active: motor 1
runs only while A1 is at 5 V, motor 2 only while A2 is at 5 V. That makes a
simple hardware enable.

## What bit us on the bench

- **Reads work in every mode, writes do not.** `M2: get` answers in Analog mode
  too, so the link looks healthy while every `M2: 205` is silently ignored. If a
  set command does not change the `get` readback, the board is not in USB mode.
- **Analog mode with nothing wired runs the motor.** S1/S2 are pulled to 0 V
  inside the board and in bi-directional Analog mode 0 V is full reverse
  (2.5 V is stop). Set the switches before connecting motor power.
- **No serial timeout by default.** A set command stays in force until it is
  replaced, even with the cable pulled. The driver therefore zeroes every
  channel on connect, on rebuild and on shutdown. A timeout can be configured
  with DEScribe if the application needs one.
- In real USB mode S1/S2 read as analog inputs again (about -2036 when
  floating); in Serial or User mode they read 0.

## Plain text protocol (what the driver uses)

Lines end in CR LF. Values are -2047..2047 (full reverse .. full forward).

| Send | Meaning | Reply |
|---|---|---|
| `M1: 205` | motor 1 to +10 % | none |
| `M2: 0` | motor 2 stop | none |
| `M1: get` | output duty | `M1: 205` |
| `M1: getb` | supply voltage, tenths of a volt | `M1:B240` |
| `M2: getc` | motor current, tenths of an amp (noisy by a few amps) | `M2:C-20` |
| `M2: gett` | output-stage temperature, deg C | `M2:T30` |
| `S1: get`, `A1: get` | signal / aux inputs | `S1: -2036` |
| `M1: shutdown` / `M1: startup` | hard-brake the channel / return to normal | none |

## In the app

MOD Drv editor, tabs **Brushed Units** and **Brushed Motors**. One unit is one
motor channel: drive model + motor entry + COM port + channel. Two units may
share a COM port when they use different channels (motor 1 and motor 2 of one
Sabertooth); one worker thread per port serializes both.

Speed is percent of full output, -100..100. The motor entry applies Max %,
Slew %/s and Reverse in software. A channel starts **disabled**; speed commands
are held at zero until it is enabled.

Expressions:

```
"BRUSH:Conveyor.ENABLE" = static.runSystem
"BRUSH:Conveyor.SPEED"  = 25            // percent
"BRUSH:Conveyor.STOP"   = 1             // acts while >= 1
amps = "BRUSH:Conveyor".CURRENT         // also .SPEED .VOLTAGE .TEMP .ENABLED .RUNNING .FAULT
```

`.FAULT` goes true (and the Drive widget shows the reason) when a non-zero
command keeps reading back as zero for 1.5 s, which is the signature of the
wrong DIP mode or an open emergency stop.
