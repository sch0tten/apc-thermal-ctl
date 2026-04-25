#!/usr/bin/env python3
"""
Discover APC PDUs via ARP broadcast. Pure-Python, no system binaries.

Usage:
    sudo ./discover.py --list-ifaces                 # show usable NICs
    sudo ./discover.py -I enp3s0                     # sweep iface's own subnet
    sudo ./discover.py -I enp3s0 -n 192.168.10.0/24  # sweep explicit CIDR
    sudo ./discover.py -I enp3s0 -i 192.168.10.100   # fingerprint one IP (ARPs it)
         ./discover.py -i 192.168.10.100             # fingerprint one IP (no ARP, no root)

ARP sweep needs root / CAP_NET_RAW. SNMP + HTTP fingerprint probes don't.
"""
import os
import sys
from pathlib import Path

# Auto-reexec into sibling .venv if present and we're not already in it.
_here = Path(__file__).resolve().parent
_venv = _here / ".venv"
_venv_py = _venv / "bin" / "python"
if _venv_py.exists() and Path(sys.prefix).resolve() != _venv.resolve():
    os.execv(str(_venv_py), [str(_venv_py), __file__, *sys.argv[1:]])

import argparse
import asyncio
import fcntl
import ipaddress
import re
import socket
import struct

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData, ContextData, ObjectIdentity, ObjectType, SnmpEngine,
    UdpTransportTarget, get_cmd,
)
from scapy.all import ARP, Ether, get_if_addr, get_if_list, srp

APC_OUIS = {
    "00:c0:b7",  # American Power Conversion Corp
    "00:40:9d",  # APC legacy
    "28:29:86",  # Schneider Electric
    "00:0d:9d",  # Schneider Electric
}
SYS_DESCR_OID = "1.3.6.1.2.1.1.1.0"
SIOCGIFNETMASK = 0x891B


def get_if_netmask(iface):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        return socket.inet_ntoa(fcntl.ioctl(
            s.fileno(), SIOCGIFNETMASK,
            struct.pack("256s", iface[:15].encode()),
        )[20:24])
    finally:
        s.close()


def iface_cidr(iface):
    ip = get_if_addr(iface)
    if not ip or ip == "0.0.0.0":
        return None
    mask = get_if_netmask(iface)
    return str(ipaddress.ip_network(f"{ip}/{mask}", strict=False))


def list_interfaces():
    rows = []
    for name in get_if_list():
        if name == "lo":
            continue
        try:
            ip = get_if_addr(name) or "-"
            mask = get_if_netmask(name) if ip != "-" else "-"
            cidr = iface_cidr(name) or "-"
        except OSError as e:
            ip, mask, cidr = "?", "?", f"err: {e}"
        rows.append((name, ip, mask, cidr))
    return rows


def is_apc_oui(mac):
    return bool(mac) and mac[:8].lower() in APC_OUIS


def arp_sweep(cidr, iface, timeout=2):
    ans, _ = srp(
        Ether(dst="ff:ff:ff:ff:ff:ff") / ARP(pdst=cidr),
        iface=iface, timeout=timeout, verbose=False,
    )
    return [(r.psrc, r.hwsrc.lower()) for _, r in ans]


def arp_single(ip, iface, timeout=2):
    ans, _ = srp(
        Ether(dst="ff:ff:ff:ff:ff:ff") / ARP(pdst=ip),
        iface=iface, timeout=timeout, verbose=False,
    )
    for _, r in ans:
        return r.hwsrc.lower()
    return None


async def snmp_sysdescr(ip, community="public", timeout=1.0):
    try:
        target = await UdpTransportTarget.create((ip, 161), timeout=timeout, retries=0)
        errInd, errStat, _, varBinds = await get_cmd(
            SnmpEngine(),
            CommunityData(community, mpModel=1),
            target, ContextData(),
            ObjectType(ObjectIdentity(SYS_DESCR_OID)),
        )
        if errInd or errStat:
            return None
        for vb in varBinds:
            return str(vb[1]).strip()
    except Exception:
        return None


def http_banner(ip, timeout=2):
    for port in (80, 443):
        try:
            s = socket.create_connection((ip, port), timeout=timeout)
            s.sendall(b"GET / HTTP/1.0\r\nHost: " + ip.encode() + b"\r\n\r\n")
            s.settimeout(timeout)
            data = b""
            while len(data) < 8192:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
            s.close()
            text = data.decode("latin-1", errors="replace")
            m = re.search(r"<title>([^<]+)</title>", text, re.I)
            if m:
                return m.group(1).strip()
            return text.split("\r\n", 1)[0]
        except (socket.timeout, ConnectionError, OSError):
            continue
    return None


async def fingerprint(ip, mac):
    sysd, banner = await asyncio.gather(
        snmp_sysdescr(ip),
        asyncio.to_thread(http_banner, ip),
    )
    is_apc = (
        is_apc_oui(mac)
        or (sysd and "APC" in sysd.upper())
        or (banner and "APC" in banner.upper())
    )
    return {"ip": ip, "mac": mac, "sysdescr": sysd, "banner": banner, "is_apc": bool(is_apc)}


def print_results(fps):
    apc = []
    print(f"\n{'STATUS':<8} {'IP':<16} {'MAC':<18} sysDescr")
    print("-" * 78)
    for fp in fps:
        tag = " APC  " if fp["is_apc"] else "      "
        sd = (fp["sysdescr"] or "")[:40]
        print(f"[{tag}] {fp['ip']:<16} {fp['mac'] or '-':<18} {sd}")
        if fp["is_apc"]:
            apc.append(fp)
    print(f"\n[*] {len(apc)} APC device(s) found")
    for a in apc:
        print(f"    {a['ip']}  mac={a['mac']}  banner={a['banner']}")
    if apc:
        print(f"\n[*] next: ./setup_snmpv3.py -i {apc[0]['ip']}")


def need_root():
    if os.geteuid() != 0:
        print("[!] ARP broadcast needs root / CAP_NET_RAW. Re-run with sudo.", file=sys.stderr)
        sys.exit(1)


async def amain():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list-ifaces", action="store_true",
                    help="list NICs with IP/netmask/CIDR and exit")
    ap.add_argument("-I", "--iface", help="NIC to use for ARP sweep")
    ap.add_argument("-n", "--network",
                    help="CIDR to sweep (default: derive from --iface)")
    ap.add_argument("-i", "--ip", help="single IP to fingerprint")
    ap.add_argument("-t", "--timeout", type=float, default=2.0,
                    help="ARP timeout in seconds (default: 2)")
    args = ap.parse_args()

    if args.list_ifaces:
        print(f"{'IFACE':<12} {'IP':<16} {'NETMASK':<16} CIDR")
        print("-" * 66)
        for name, ip, mask, cidr in list_interfaces():
            print(f"{name:<12} {ip:<16} {mask:<16} {cidr}")
        return

    # single-IP mode without iface = fingerprint only (no ARP, no root)
    if args.ip and not args.iface:
        fp = await fingerprint(args.ip, None)
        print_results([fp])
        return

    if not args.iface:
        print("[!] -I/--iface required for sweep. Try --list-ifaces", file=sys.stderr)
        sys.exit(2)

    if args.ip:
        need_root()
        print(f"[*] arping {args.ip} on {args.iface}...", file=sys.stderr)
        mac = arp_single(args.ip, args.iface, timeout=args.timeout)
        if not mac:
            print(f"[!] no ARP reply from {args.ip}", file=sys.stderr)
        fp = await fingerprint(args.ip, mac)
        print_results([fp])
        return

    cidr = args.network or iface_cidr(args.iface)
    if not cidr:
        print(f"[!] couldn't derive CIDR from {args.iface}; pass -n explicitly",
              file=sys.stderr)
        sys.exit(2)

    need_root()
    print(f"[*] ARP sweep {cidr} on {args.iface}...", file=sys.stderr)
    pairs = arp_sweep(cidr, args.iface, timeout=args.timeout)
    print(f"[*] {len(pairs)} hosts responded", file=sys.stderr)
    pairs.sort(key=lambda p: tuple(int(x) for x in p[0].split(".")))

    sem = asyncio.Semaphore(32)

    async def bounded_fp(ip, mac):
        async with sem:
            return await fingerprint(ip, mac)

    fps = await asyncio.gather(*(bounded_fp(ip, mac) for ip, mac in pairs))
    print_results(fps)


if __name__ == "__main__":
    asyncio.run(amain())
