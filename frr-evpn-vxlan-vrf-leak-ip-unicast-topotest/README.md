# FRR EVPN VXLAN, local leak of type-5 routes between VRFs (topotest)

Unlike the other labs of this repository, this one is not a containerlab lab:
it is an FRR topotest. It reproduces the topology of
[frr-evpn-vxlan-vrf-leak-ip-unicast](../frr-evpn-vxlan-vrf-leak-ip-unicast/)
and checks, test by test, what
[FRR issue #17920](https://github.com/FRRouting/frr/issues/17920) describes
and what [FRR PR #25044](https://github.com/FRRouting/frr/pull/25044)
("bgpd: leak the EVPN type-5 routes between the local VRFs") changes.

Two VTEPs have two VRFs each, and each VRF imports the EVPN route-target of
the other one. A route that a VTEP learns in vrf1 from a BGP unicast peer (a
load balancer) is exported as a type-5 route and imported into vrf2 by the
*other* VTEP, but not by vrf2 of the *same* VTEP: that is the issue. The PR
makes the local VRF import it too. The lab also checks that vrf2 keeps the
load balancing of vrf1: when vrf1 has two equal-cost paths (two load
balancers), vrf2 of the same VTEP must use both. An earlier revision of the PR
imported only the best path; the current one imports both.

Addressing: the VIP 203.0.113.1/32 and 192.0.2.2/32 are documentation blocks
(RFC 5737); the underlay, the VTEPs and 10.0.110.0/24 keep the private
(RFC 1918) addresses of the original lab and of the issue, so that the
outputs quoted in the issue can be compared directly.

## Topology

```
  lb1 10.0.110.2 --+
                   +-- s2 -- r1-eth1 [ r1 ] r1-eth0 -- s1 -- r2-eth0 [ r2 ]
  lb2 10.0.110.3 --+         VTEP 10.10.10.1  10.0.0.1/24    10.0.0.2/24  VTEP 10.10.10.2

  lb1 and lb2: iBGP unicast peers of r1 in vrf1, both announce 203.0.113.1/32
  r1 and r2:   iBGP (IPv4 unicast for the loopbacks, L2VPN EVPN), AS 64600

  On r1 and on r2:
    vrf1  L3VNI 100  RD 64600:100  RT export 64600:100  10.0.110.1/24 (L2VNI 110)
    vrf2  L3VNI 200  RD 64600:200  RT export 64600:200  r1 only: 192.0.2.2/32 on lo2
    both VRFs import RT 64600:100 and RT 64600:200, and advertise ipv4 unicast
```

Each VTEP uses a single VXLAN device (`vx0`, `external`, VLAN n mapped to
VNI n) on a VLAN-aware bridge (`br0`), like the original lab. `r1-eth1` is an
untagged access port of VLAN 110.

## Configuration variants

The environment variable `EVPN_LEAK_VARIANT` selects the configuration of r1
and r2 (`r1/frr-<variant>.conf`, `r2/frr-<variant>.conf`):

| Variant | Configuration |
|---------|---------------|
| `rt` (default) | The VRFs only import the EVPN route-target of each other, as in the issue. |
| `vpn` | `rt` plus a leak between vrf1 and vrf2 through the VPN table (`rd vpn export`, `rt vpn import/export` with route-targets 65522:x, `import vpn`, `export vpn`), on both VTEPs. |

The `vpn` variant is modelled on the workaround described in issue #17920.
Its route-maps are a minimal reconstruction written for this lab, not the
route-maps of the issue reporter's production setup (which were not
published):

- `route-map vpn import VPN_LEAK_IN` drops the routes whose next hop is a
  VTEP: the sibling VRF already imports them through the EVPN route-targets,
  and leaking them again through the VPN table installs them with a wrong VNI.
- `advertise ipv4 unicast route-map EVPN_OUT` drops the routes carrying a
  65522:x route-target, so that a leaked route is not exported a second time
  as a type-5 route under the RD of the importing VRF.

## Run

Requirements: an FRR source tree with the topotest environment set up and FRR
built and installed (see the
[topotest documentation](https://docs.frrouting.org/projects/dev-guide/en/latest/topotests.html)),
Linux >= 5.7 (single VXLAN device). Copy this directory into
`tests/topotests/` under an FRR-style name (the test module is named after
it), then run it from `tests/topotests/`:

```bash
cp -r frr-evpn-vxlan-vrf-leak-ip-unicast-topotest /path/to/frr/tests/topotests/bgp_evpn_rt5_vrf_leak_lb
cd /path/to/frr/tests/topotests

# variant rt (default)
sudo -E python3 -m pytest -v -rA bgp_evpn_rt5_vrf_leak_lb

# variant vpn
sudo -E EVPN_LEAK_VARIANT=vpn python3 -m pytest -v -rA bgp_evpn_rt5_vrf_leak_lb
```

The test only uses the topotest library of FRR master: it runs on a tree with
or without the PR. Every check polls for about one minute before it fails.

## Tests

| Test | What it checks |
|------|----------------|
| `test_converge` | Preconditions: the EVPN and unicast sessions are up, r1 vrf1 has 203.0.113.1/32 through lb1 **and** lb2, r2 vrf1 has it from r1 over EVPN. The other tests are skipped if this one fails. |
| `test_r1_vrf2_imports_vip` | r1 vrf2 has 203.0.113.1/32 through vrf1 of r1 (`l2vni110`). This is the issue: it fails without the PR and without the `vpn` workaround. |
| `test_connected_subnet_via_local_vrf` | On r1 and on r2, vrf2 reaches 10.0.110.0/24 through vrf1 of the same router (`dev vrf1`), not through the VXLAN tunnel to the other VTEP. |
| `test_r2_evpn_routes_no_duplicate_type5` | r2 still reaches the routes of r1 over EVPN with exactly one VXLAN next hop and the VNI of the originating VRF: 203.0.113.1/32 in vrf2 with VNI 100, 192.0.2.2/32 in vrf1 with VNI 200. On r1 and r2, 203.0.113.1/32, 10.0.110.0/24 and 192.0.2.2/32 are each under one RD only, that of their own VRF (a leaked route exported again would also appear under the RD of the importing VRF). Checked again 10 s later. |
| `test_r1_vrf2_vip_multipath` | Since r1 vrf1 has both 10.0.110.2 and 10.0.110.3 as next hops for 203.0.113.1/32, r1 vrf2 must have both too. |

Unlike most FRR topotests, a failing test does not skip the following ones:
they only observe the converged lab, so each of them reports its own result.

## Results

Measured with PR #25044 at 3e911bbfa6 and its merge base 72a0a6ac22 (FRR
master), on Linux 6.12. Both VTEPs run the same build.

| Test | base, `rt` | PR, `rt` | base, `vpn` | PR, `vpn` |
|------|------------|----------|-------------|-----------|
| `test_converge` | pass | pass | pass | pass |
| `test_r1_vrf2_imports_vip` | **fail** | pass | pass | pass |
| `test_connected_subnet_via_local_vrf` | **fail** | pass | pass | pass |
| `test_r2_evpn_routes_no_duplicate_type5` | pass | pass | pass | pass |
| `test_r1_vrf2_vip_multipath` | **fail** | pass | pass | pass |

Without the PR and without the workaround (base, `rt`), r1 vrf2 has no route
to 203.0.113.1/32 and reaches 10.0.110.0/24 through r2: this is the issue.

With the PR (`rt`), r1 vrf2 gets the route with both next hops of vrf1:

```console
r1# ip route show vrf vrf1 203.0.113.1/32
203.0.113.1 nhid 42 proto bgp metric 20
	nexthop via 10.0.110.2 dev l2vni110 weight 1
	nexthop via 10.0.110.3 dev l2vni110 weight 1
r1# ip route show vrf vrf2 203.0.113.1/32
203.0.113.1 nhid 42 proto bgp metric 20
	nexthop via 10.0.110.2 dev l2vni110 weight 1
	nexthop via 10.0.110.3 dev l2vni110 weight 1
```

An earlier revision of the PR (560db32309) imported only the best path of
vrf1, and `test_r1_vrf2_vip_multipath` failed with it:

```console
r1# ip route show vrf vrf2 203.0.113.1/32
203.0.113.1 nhid 35 via 10.0.110.2 dev l2vni110 proto bgp metric 20
```

The leak through the VPN table (`vpn`, with or without the PR) also gives r1
vrf2 both next hops.

## Files

| File | Content |
|------|---------|
| `test_bgp_evpn_rt5_vrf_leak_lb.py` | Topology, interface setup and tests |
| `r1/frr-rt.conf`, `r2/frr-rt.conf` | VTEP configurations, variant `rt` |
| `r1/frr-vpn.conf`, `r2/frr-vpn.conf` | VTEP configurations, variant `vpn` |
| `lb1/frr.conf`, `lb2/frr.conf` | Load balancers |
