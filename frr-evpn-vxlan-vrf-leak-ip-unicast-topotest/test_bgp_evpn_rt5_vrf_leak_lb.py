#!/usr/bin/env python
# SPDX-License-Identifier: ISC

"""
EVPN type-5 routes leaked between two local VRFs of a VTEP, with two load
balancers announcing the same /32 (FRR issue #17920, PR #25044).

    lb1 10.0.110.2 --+
                     +-- s2 -- r1 VTEP 10.10.10.1 -- s1 -- r2 VTEP 10.10.10.2
    lb2 10.0.110.3 --+

r1 and r2 (AS 64600) have an iBGP EVPN session. On both, vrf1 (L3VNI 100,
RT 64600:100) and vrf2 (L3VNI 200, RT 64600:200) import the route-target of
each other and advertise their IPv4 unicast routes as type-5 routes.
10.0.110.0/24 is in vrf1 on both VTEPs (L2VNI 110). lb1 and lb2 are iBGP
unicast peers of r1 in vrf1 and both announce 203.0.113.1/32. r1 has
192.0.2.2/32 on lo2 in vrf2. Each VTEP uses a single VXLAN device (vx0) on a
VLAN-aware bridge (br0).

EVPN_LEAK_VARIANT selects the configuration of r1 and r2:
  rt   (default) the VRFs only import the EVPN route-target of each other
  vpn  "rt" plus a leak between vrf1 and vrf2 through the VPN table, modelled
       on the workaround described in issue #17920 (minimal route-maps)
"""

import os
import re
import sys
from functools import partial
from time import sleep

import pytest

CWD = os.path.dirname(os.path.realpath(__file__))
sys.path.append(os.path.join(CWD, "../"))

# pylint: disable=C0413
from lib import topotest
from lib.common_config import required_linux_kernel_version, step
from lib.evpn import evpn_type5_route_distinguishers
from lib.topogen import Topogen, get_topogen
from lib.topolog import logger

pytestmark = [pytest.mark.bgpd]

VARIANT = os.environ.get("EVPN_LEAK_VARIANT", "rt")

VIP = "203.0.113.1/32"
SUBNET = "10.0.110.0/24"
LO2 = "192.0.2.2/32"
LB_NEXTHOPS = {"10.0.110.2", "10.0.110.3"}

# router: (VTEP address, router MAC)
VTEPS = {
    "r1": ("10.10.10.1", "aa:bb:cc:00:00:01"),
    "r2": ("10.10.10.2", "aa:bb:cc:00:00:02"),
}
VRFS = (("vrf1", 1001), ("vrf2", 1002))
# (VLAN = VNI, VRF, SVI): the L2VNI of 10.0.110.0/24 and the two L3VNIs
SVIS = (
    (110, "vrf1", "l2vni110"),
    (100, "vrf1", "l3vni100"),
    (200, "vrf2", "l3vni200"),
)

# Each type-5 prefix must be originated under the RD of its own VRF only.
TYPE5_RDS = {VIP: "64600:100", SUBNET: "64600:100", LO2: "64600:200"}
# (VRF, prefix, VNI) of routes of r1 that r2 must reach with that VNI only
R2_VXLAN_ROUTES = (("vrf2", VIP, 100), ("vrf1", LO2, 200))

ENCAP_RE = re.compile(r"encap ip id (\d+) src \S+ dst (\S+)")

# Set by test_converge once the lab has converged.
CONVERGED = {"done": False}


def build_topo(tgen):
    for name in ("r1", "r2", "lb1", "lb2"):
        tgen.add_router(name)

    # r1-eth0 -- r2-eth0: underlay and EVPN session
    switch = tgen.add_switch("s1")
    switch.add_link(tgen.gears["r1"])
    switch.add_link(tgen.gears["r2"])

    # r1-eth1 (access port of VLAN 110) -- lb1-eth0, lb2-eth0
    switch = tgen.add_switch("s2")
    switch.add_link(tgen.gears["r1"])
    switch.add_link(tgen.gears["lb1"])
    switch.add_link(tgen.gears["lb2"])


def plumb_vtep(router, vtep, rmac):
    """VRFs, a VLAN-aware bridge br0 and a single VXLAN device vx0 mapping
    VLAN n to VNI n. The SVIs inherit the bridge MAC, which is the router MAC
    of the L3VNIs."""
    cmds = []
    for vrf, table in VRFS:
        cmds += [
            "ip link add {} type vrf table {}".format(vrf, table),
            "ip link set {} up".format(vrf),
        ]
    cmds += [
        "ip link add br0 type bridge stp_state 0 vlan_filtering 1 mcast_snooping 0",
        "ip link set br0 address {}".format(rmac),
        "ip link set br0 up",
        "ip link add vx0 type vxlan dstport 4789 local {} nolearning external".format(
            vtep
        ),
        "ip link set vx0 master br0",
        "bridge link set dev vx0 vlan_tunnel on",
        "bridge link set dev vx0 neigh_suppress on",
        "bridge link set dev vx0 learning off",
        "bridge vlan del vid 1 dev vx0",
        "ip link set vx0 up",
    ]
    for vni, vrf, svi in SVIS:
        cmds += [
            "bridge vlan add vid {} dev br0 self".format(vni),
            "bridge vlan add vid {} dev vx0".format(vni),
            "bridge vlan add vid {0} dev vx0 tunnel_info id {0}".format(vni),
            "ip link add link br0 name {} type vlan id {}".format(svi, vni),
            "ip link set {} master {}".format(svi, vrf),
            "ip link set {} up".format(svi),
        ]
    for cmd in cmds:
        router.cmd_raises(cmd)


def setup_module(mod):
    if VARIANT not in ("rt", "vpn"):
        pytest.fail(
            "EVPN_LEAK_VARIANT must be 'rt' or 'vpn', not {!r}".format(VARIANT)
        )
    if not topotest.platform_has_vrf():
        pytest.skip("platform does not support VRF")
    if not topotest.platform_has_evpn():
        pytest.skip("platform does not support EVPN")
    if required_linux_kernel_version("5.7") is not True:
        pytest.skip("the single VXLAN device needs Linux >= 5.7")

    tgen = Topogen(build_topo, mod.__name__)
    tgen.start_topology()

    for rname, (vtep, rmac) in VTEPS.items():
        plumb_vtep(tgen.gears[rname], vtep, rmac)
    r1 = tgen.gears["r1"]
    r1.cmd_raises("ip link set r1-eth1 master br0")
    r1.cmd_raises("bridge vlan del vid 1 dev r1-eth1")
    r1.cmd_raises("bridge vlan add vid 110 dev r1-eth1 pvid untagged")
    r1.cmd_raises("ip link add lo2 type dummy")
    r1.cmd_raises("ip link set lo2 master vrf2 up")

    logger.info("configuration variant: %s", VARIANT)
    for rname, router in tgen.routers().items():
        conf = "frr-{}.conf".format(VARIANT) if rname in VTEPS else "frr.conf"
        router.load_frr_config(os.path.join(CWD, rname, conf))
    tgen.start_router()


def teardown_module(_mod):
    get_topogen().stop_topology()


def route(rname, vrf, prefix):
    "zebra JSON of one route"
    cmd = "show ip route vrf {} {} json".format(vrf, prefix)
    return get_topogen().gears[rname].vtysh_cmd(cmd, isjson=True)


def fib_nexthops(output, prefix):
    "Nexthops of the installed entry that are in the FIB"
    for entry in output.get(prefix, []):
        if entry.get("installed"):
            return [nh for nh in entry.get("nexthops", []) if nh.get("fib")]
    return []


def kernel_route(rname, vrf, prefix):
    cmd = "ip route show vrf {} {}".format(vrf, prefix)
    return get_topogen().gears[rname].cmd(cmd).strip()


def wait_for(func, what=None):
    "Poll func for about one minute until it returns what; return the last result"
    _, result = topotest.run_and_expect(func, what, count=60, wait=1)
    return result


def skip_unless_converged():
    """The tests after test_converge only observe the converged lab and change
    nothing: one of them failing must not skip the others (which
    routers_have_failure() would do), but none makes sense if a daemon died or
    if the lab did not converge."""
    tgen = get_topogen()
    errors = "".join(r.check_router_running() for r in tgen.routers().values())
    if errors:
        pytest.skip(errors)
    if not CONVERGED["done"]:
        pytest.skip("the lab did not converge (see test_converge)")


def check_json(rname, cmd, expected):
    output = get_topogen().gears[rname].vtysh_cmd(cmd, isjson=True)
    return topotest.json_cmp(output, expected)


def check_route(rname, vrf, prefix, expected):
    return topotest.json_cmp(route(rname, vrf, prefix), {prefix: [expected]})


def check_subnet_through_vrf1(rname):
    "vrf2 reaches SUBNET through vrf1 of the same router, never through a VTEP"
    output = route(rname, "vrf2", SUBNET)
    expected = {
        "protocol": "bgp",
        "installed": True,
        "nexthops": [{"fib": True, "directlyConnected": True, "interfaceName": "vrf1"}],
    }
    diff = topotest.json_cmp(output, {SUBNET: [expected]})
    if diff:
        return diff
    remote = [nh for nh in fib_nexthops(output, SUBNET) if nh.get("ip")]
    if remote:
        return "FIB nexthops through a remote VTEP: {}".format(remote)
    return None


def vxlan_nexthops(rname, vrf, prefix):
    "(VNI, VTEP) of every VXLAN nexthop of the kernel route"
    return [
        (int(vni), dst)
        for vni, dst in ENCAP_RE.findall(kernel_route(rname, vrf, prefix))
    ]


def type5_rds(rname, prefix):
    return sorted(
        set(evpn_type5_route_distinguishers(get_topogen().gears[rname], prefix))
    )


def evpn_problems():
    """None if r2 reaches the routes of r1 through one VXLAN nexthop with the
    VNI of the originating VRF, and if every type-5 prefix is under the RD of
    its own VRF only, on r1 and r2. Otherwise, what differs."""
    problems = {}
    for vrf, prefix, vni in R2_VXLAN_ROUTES:
        found = vxlan_nexthops("r2", vrf, prefix)
        if found != [(vni, "10.10.10.1")]:
            problems["r2 {} {} (VNI, VTEP)".format(vrf, prefix)] = found
    for rname in ("r1", "r2"):
        for prefix, rd in TYPE5_RDS.items():
            found = type5_rds(rname, prefix)
            if found != ["Route Distinguisher: {}".format(rd)]:
                problems["{} type-5 {}".format(rname, prefix)] = found
    return problems or None


def vip_nexthops(vrf):
    "Addresses of the FIB nexthops of the VIP in a VRF of r1"
    return {nh.get("ip") for nh in fib_nexthops(route("r1", vrf, VIP), VIP)}


def test_converge():
    "Sessions up, r1 vrf1 has the VIP through lb1 and lb2, r2 receives it"
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    step("EVPN session between r1 and r2, unicast sessions of the load balancers")
    for rname, peer in (("r1", "10.0.0.2"), ("r2", "10.0.0.1")):
        expected = {
            "ipv4Unicast": {"peers": {peer: {"state": "Established"}}},
            "l2VpnEvpn": {"peers": {peer: {"state": "Established"}}},
        }
        diff = wait_for(partial(check_json, rname, "show bgp summary json", expected))
        assert diff is None, "{}: BGP sessions: {}".format(rname, diff)
    expected = {
        "ipv4Unicast": {
            "peers": {nh: {"state": "Established"} for nh in sorted(LB_NEXTHOPS)}
        }
    }
    diff = wait_for(
        partial(check_json, "r1", "show bgp vrf vrf1 summary json", expected)
    )
    assert diff is None, "r1: sessions with lb1 and lb2 in vrf1: {}".format(diff)

    step("r1 vrf1 has {} through both load balancers".format(VIP))
    expected = {
        "protocol": "bgp",
        "installed": True,
        "nexthops": [
            {"ip": nh, "fib": True, "interfaceName": "l2vni110"}
            for nh in sorted(LB_NEXTHOPS)
        ],
    }
    diff = wait_for(partial(check_route, "r1", "vrf1", VIP, expected))
    assert diff is None, "r1 vrf1 {}: {}".format(VIP, diff)

    step("r2 vrf1 gets {} from r1 over EVPN".format(VIP))
    expected = {
        "protocol": "bgp",
        "installed": True,
        "nexthops": [{"ip": "10.10.10.1", "fib": True}],
    }
    diff = wait_for(partial(check_route, "r2", "vrf1", VIP, expected))
    assert diff is None, "r2 vrf1 {}: {}".format(VIP, diff)
    CONVERGED["done"] = True


def test_r1_vrf2_imports_vip():
    "r1 vrf2 imports the VIP that vrf1 of the same router exports (issue #17920)"
    skip_unless_converged()

    expected = {
        "protocol": "bgp",
        "selected": True,
        "installed": True,
        "nexthops": [{"fib": True, "interfaceName": "l2vni110", "vrf": "vrf1"}],
    }
    diff = wait_for(partial(check_route, "r1", "vrf2", VIP, expected))
    kernel = kernel_route("r1", "vrf2", VIP)
    logger.info("r1 ip route show vrf vrf2 %s: %s", VIP, kernel)
    assert diff is None, "r1 vrf2 has no route to {} through vrf1: {}".format(
        VIP, diff
    )


def test_connected_subnet_via_local_vrf():
    "On r1 and r2, vrf2 reaches 10.0.110.0/24 through vrf1 of the same router"
    skip_unless_converged()

    for rname in ("r1", "r2"):
        diff = wait_for(partial(check_subnet_through_vrf1, rname))
        kernel = kernel_route(rname, "vrf2", SUBNET)
        logger.info("%s ip route show vrf vrf2 %s: %s", rname, SUBNET, kernel)
        assert diff is None, "{} vrf2 {} (kernel: {!r}): {}".format(
            rname, SUBNET, kernel, diff
        )


def test_r2_evpn_routes_no_duplicate_type5():
    "r2 still gets the routes of r1 over EVPN, each type-5 prefix has one RD"
    skip_unless_converged()

    step("r2 reaches the routes of r1 with one VNI, type-5 prefixes have one RD")
    diff = wait_for(evpn_problems)
    for vrf, prefix, _ in R2_VXLAN_ROUTES:
        kernel = kernel_route("r2", vrf, prefix)
        logger.info("r2 ip route show vrf %s %s: %s", vrf, prefix, kernel)
    assert diff is None, "EVPN state differs: {}".format(diff)

    step("Same state 10 s later: no second copy shows up late")
    sleep(10)
    diff = evpn_problems()
    assert diff is None, "EVPN state differs 10 s later: {}".format(diff)


def test_r1_vrf2_vip_multipath():
    "r1 vrf2 has the same two nexthops for the VIP as vrf1"
    skip_unless_converged()

    found = wait_for(partial(vip_nexthops, "vrf1"), LB_NEXTHOPS)
    assert found == LB_NEXTHOPS, "precondition: r1 vrf1 {} nexthops {}".format(
        VIP, sorted(found)
    )
    found = wait_for(partial(vip_nexthops, "vrf2"), LB_NEXTHOPS)
    vrf1 = kernel_route("r1", "vrf1", VIP)
    vrf2 = kernel_route("r1", "vrf2", VIP)
    logger.info("r1 ip route show vrf vrf1 %s: %s", VIP, vrf1)
    logger.info("r1 ip route show vrf vrf2 %s: %s", VIP, vrf2)
    assert found == LB_NEXTHOPS, (
        "r1 vrf2 {} has nexthops {}, vrf1 has {}\n"
        "vrf1: {}\nvrf2: {}".format(VIP, sorted(found), sorted(LB_NEXTHOPS), vrf1, vrf2)
    )


def test_memory_leak():
    tgen = get_topogen()
    if not tgen.is_memleak_enabled():
        pytest.skip("Memory leak test/report is disabled")
    tgen.report_memory_leaks()


if __name__ == "__main__":
    sys.exit(pytest.main(["-s"] + sys.argv[1:]))
