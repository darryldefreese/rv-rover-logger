#!/usr/bin/env python3
"""READ-ONLY BLE probe of Lithionics BMS. Only discovery, GATT reads, passive notifications. No writes."""
import asyncio, sys, time
from datetime import datetime
from bleak import BleakClient, BleakScanner

MAC = "6C:B2:FD:B6:B8:70"
LISTEN = float(sys.argv[1]) if len(sys.argv) > 1 else 8.0

def ts():
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]

async def main():
    print(ts(), "scanning 6s for advertisement...")
    found = await BleakScanner.discover(timeout=6.0, return_adv=True)
    for addr, (dev, adv) in found.items():
        if addr.upper() == MAC or (adv.local_name or "").startswith("Li"):
            print(ts(), "ADV", addr, "name=", adv.local_name, "rssi=", adv.rssi,
                  "uuids=", adv.service_uuids, "mfr=", {k: v.hex() for k, v in adv.manufacturer_data.items()},
                  "svcdata=", {k: v.hex() for k, v in adv.service_data.items()})
    dev = None
    for addr, (d, adv) in found.items():
        if addr.upper() == MAC:
            dev = d
    client = BleakClient(dev or MAC, timeout=15.0)
    t0 = time.monotonic()
    await client.connect()
    print(ts(), "connected in %.2fs" % (time.monotonic() - t0), "mtu=", getattr(client, "mtu_size", None))
    try:
        notify_chars = []
        for svc in client.services:
            print("SERVICE", svc.uuid, svc.description)
            for ch in svc.characteristics:
                line = f"  CHAR {ch.uuid} handle={ch.handle} props={','.join(ch.properties)}"
                if "read" in ch.properties:
                    try:
                        v = await client.read_gatt_char(ch)
                        line += f" value={bytes(v).hex()} ascii={bytes(v)!r}"
                    except Exception as e:
                        line += f" read_error={type(e).__name__}: {e}"
                for d in ch.descriptors:
                    try:
                        dv = await client.read_gatt_descriptor(d.handle)
                        line += f"\n    DESC {d.uuid} {bytes(dv).hex()} {bytes(dv)!r}"
                    except Exception as e:
                        line += f"\n    DESC {d.uuid} err {e}"
                print(line)
                if "notify" in ch.properties or "indicate" in ch.properties:
                    notify_chars.append(ch)
        frames = []
        def mk(ch):
            def cb(_, data):
                frames.append((time.monotonic(), ch.uuid, bytes(data)))
                print(ts(), "NOTIFY", ch.uuid[:8], len(data), bytes(data).hex(), repr(bytes(data)))
            return cb
        started = []
        for ch in notify_chars:
            # skip standard GAP/GATT service-changed etc? subscribe to all except 0x2A05 optional; harmless passive
            try:
                await client.start_notify(ch, mk(ch))
                started.append(ch)
                print(ts(), "subscribed", ch.uuid)
            except Exception as e:
                print(ts(), "subscribe failed", ch.uuid, e)
        await asyncio.sleep(LISTEN)
        for ch in started:
            try:
                await client.stop_notify(ch)
            except Exception:
                pass
        print(ts(), f"captured {len(frames)} notification packets")
    finally:
        await client.disconnect()
        print(ts(), "disconnected")

asyncio.run(main())
