# SPDX-License-Identifier: Apache-2.0

import random

from bus2csr import bytes2int
from common_flow_active import FlowActiveTestInterface
from hci import (
    ErrorStatus,
    ResponseDescriptor,
    address_assignment_descriptor,
    dat_entry,
    immediate_transfer_descriptor_direct,
)
from utils import expect_with_timeout

import cocotb
from cocotb.regression import TestFactory
from cocotb.result import SimTimeoutError
from cocotb.triggers import ClockCycles, RisingEdge

ENTDAA_CCC = 0x07
BROADCAST_WRITE_BYTE = 0xFC  # 0x7E, RnW = 0
BROADCAST_READ_BYTE = 0xFD  # 0x7E, RnW = 1
DAT_DEPTH = 32
DCT_ENTRY_BYTES = 16
SETTLE_CYCLES = 6
HANG_TIMEOUT_US = 400


def bus_inputs(dut):
    """Handle of the module whose bus-side inputs (nack, read byte) the test drives."""
    return dut.i3c_flow_active.xcontroller_flow_active.xcontroller_active_flow_active


async def pulse_fmt_done(dut, nack=False):
    bus = bus_inputs(dut)
    await RisingEdge(dut.aclk)
    bus.fmt_receive_nack.value = int(nack)
    dut.fmt_fifo_rdone_i.value = 1
    await RisingEdge(dut.aclk)
    dut.fmt_fifo_rdone_i.value = 0
    bus.fmt_receive_nack.value = 0


async def pulse_read_byte(dut, byte):
    bus = bus_inputs(dut)
    await RisingEdge(dut.aclk)
    bus.fmt_byte_in.value = byte
    bus.fmt_flag_read_valid.value = 1
    await RisingEdge(dut.aclk)
    bus.fmt_flag_read_valid.value = 0
    bus.fmt_byte_in.value = 0


async def wait_for_fmt_byte(dut, byte, what, max_cycles=2000):
    for _ in range(max_cycles):
        await RisingEdge(dut.aclk)
        if dut.fmt_fifo_rvalid_o.value == 1 and dut.fmt_byte_o.value.integer == byte:
            return
    raise AssertionError(f"Controller never presented {what} (fmt byte {byte:#04x})")


async def entdaa_bus_model(dut, targets, ack_broadcast_header=True):
    """Plays the bus side of ENTDAA for `targets`; returns the 7-bit address sent to each target."""
    assigned_addrs = []

    await wait_for_fmt_byte(dut, BROADCAST_WRITE_BYTE, "the 7E/W broadcast header")
    await ClockCycles(dut.aclk, SETTLE_CYCLES)
    await pulse_fmt_done(dut, nack=not ack_broadcast_header)
    if not ack_broadcast_header:
        return assigned_addrs

    await wait_for_fmt_byte(dut, ENTDAA_CCC, "the ENTDAA CCC byte")
    await ClockCycles(dut.aclk, SETTLE_CYCLES)
    await pulse_fmt_done(dut)

    for target in targets + [None]:
        await wait_for_fmt_byte(dut, BROADCAST_READ_BYTE, "the 7E/R header")
        await ClockCycles(dut.aclk, SETTLE_CYCLES)
        if target is None:
            await pulse_fmt_done(dut, nack=True)
            break
        await pulse_fmt_done(dut)
        for byte in target["bytes"]:
            await ClockCycles(dut.aclk, 3)
            await pulse_read_byte(dut, byte)
        await ClockCycles(dut.aclk, SETTLE_CYCLES)
        assigned_addrs.append(dut.fmt_byte_o.value.integer >> 1)
        await pulse_fmt_done(dut)
    return assigned_addrs


async def serve_fmt_done(dut):
    """Acknowledges every fmt byte the controller presents, as an always-ACKing bus would."""
    while True:
        await ClockCycles(dut.aclk, 5)
        dut.fmt_fifo_rdone_i.value = 1
        await ClockCycles(dut.aclk, 1)
        dut.fmt_fifo_rdone_i.value = 0


async def watch_hdr_exit(dut, seen):
    while True:
        await RisingEdge(dut.aclk)
        if dut.unhandled_unexp_nak_o.value == 1:
            seen.append(1)


async def start_testbench(dut):
    tb = FlowActiveTestInterface(dut)
    await tb.setup()
    dut.fmt_fifo_rdone_i.value = 0
    dut.fmt_fifo_rready_i.value = 1
    await ClockCycles(dut.aclk, 100)
    return tb


def random_targets(count):
    pids = random.sample(range(1, 2**48), count)
    targets = []
    for pid in pids:
        bcr = random.getrandbits(8)
        dcr = random.getrandbits(8)
        raw_bytes = [(pid >> shift) & 0xFF for shift in range(40, -8, -8)] + [bcr, dcr]
        targets.append({"pid": pid, "bcr": bcr, "dcr": dcr, "bytes": raw_bytes})
    return targets


async def program_dat(tb, first_index, dynamic_addrs):
    for offset, addr in enumerate(dynamic_addrs):
        entry = dat_entry(
            static_addr=0, ibi_payload=0, ibi_reject=0, crr_reject=0, ts=0, ring_id=0,
            dynamic_addr=addr, dev_nack_retry_cnt=0, device=0,
            autocmd_mask=0, autocmd_value=0, autocmd_mode=0, autocmd_hdr_code=0,
        )  # fmt: skip
        await tb.write_dat_entry(first_index + offset, entry)


async def read_dct_entry(tb, index):
    entry_addr = tb.reg_map.DCT.DCT_MEMORY.base_addr + index * DCT_ENTRY_BYTES
    words = [bytes2int(await tb.read_csr(entry_addr + 4 * i, 4)) for i in range(4)]
    return {
        "pid": (words[0] << 16) | (words[1] & 0xFFFF),
        "dcr": words[2] & 0xFF,
        "bcr": (words[2] >> 8) & 0xFF,
        "dynamic_addr": (words[3] & 0xFF) >> 1,
    }


async def wait_for_response(dut, tb, what):
    try:
        await expect_with_timeout(
            dut.i3c_flow_active.hci_resp_empty, 0, tb.clk, HANG_TIMEOUT_US, "us"
        )
    except SimTimeoutError:
        raise AssertionError(
            f"No response descriptor for {what} within {HANG_TIMEOUT_US} us"
        ) from None
    resp = ResponseDescriptor(0, 0, 0)
    resp.from_int(await tb.get_response_desc())
    return resp


async def put_entdaa_command(tb, tid, device_count, first_index):
    cmd_desc = address_assignment_descriptor(
        tid=tid,
        cmd=ENTDAA_CCC,
        device_index=first_index,
        device_count=device_count,
        wroc=True,
        toc=True,
    )
    await tb.put_command_desc(cmd_desc.to_int())


async def entdaa_assigns_each_target_its_own_dat_address(dut, target_count, first_dat_index):
    """Every ENTDAA target receives the address of its own DAT entry and gets its own DCT entry."""
    tb = await start_testbench(dut)

    dat_addrs = random.sample(range(0x10, 0x70), target_count)
    targets = random_targets(target_count)
    tid = random.randint(1, 15)
    await program_dat(tb, first_dat_index, dat_addrs)
    await put_entdaa_command(tb, tid, target_count, first_dat_index)

    bus_task = cocotb.start_soon(entdaa_bus_model(dut, targets))
    resp = await wait_for_response(dut, tb, "ENTDAA")
    assigned_addrs = await bus_task

    assert assigned_addrs == dat_addrs, (
        f"Targets were assigned {[hex(a) for a in assigned_addrs]}, "
        f"DAT[{first_dat_index}..] holds {[hex(a) for a in dat_addrs]}"
    )
    assert resp.tid == tid
    assert resp.err_status == ErrorStatus.SUCCESS, f"ENTDAA status {resp.err_status!r}"
    assert resp.data_length == 0, f"{resp.data_length} targets left unassigned"

    dct_table_index = await tb.busIf.read_csr_field(
        tb.reg_map.I3CBASE.DCT_SECTION_OFFSET.base_addr,
        tb.reg_map.I3CBASE.DCT_SECTION_OFFSET.TABLE_INDEX,
    )
    for position, target in enumerate(targets):
        dct = await read_dct_entry(tb, dct_table_index + position)
        expected = {
            "pid": target["pid"], "dcr": target["dcr"], "bcr": target["bcr"],
            "dynamic_addr": dat_addrs[position],
        }  # fmt: skip
        assert dct == expected, f"DCT[{position}] is {dct}, expected {expected}"


async def entdaa_without_header_ack_responds_and_recovers(dut):
    """A NACK on the 7E/W of ENTDAA yields an ADDRESS_HEADER response and leaves the controller usable."""
    tb = await start_testbench(dut)

    entdaa_tid, write_tid = 3, 5
    await put_entdaa_command(tb, entdaa_tid, 2, 0)
    write_desc = immediate_transfer_descriptor_direct(
        tid=write_tid, i2c=False, cmd=0, cp=False, device_address=0x50, dtt=2, mode=0,
        rnw=False, wroc=True, toc=True, data=0xBBAA,
    )  # fmt: skip
    await tb.put_command_desc(write_desc.to_int())

    hdr_exit_seen = []
    cocotb.start_soon(watch_hdr_exit(dut, hdr_exit_seen))
    assigned_addrs = await entdaa_bus_model(dut, [], ack_broadcast_header=False)
    assert assigned_addrs == []

    resp = await wait_for_response(dut, tb, "the NACKed ENTDAA")
    assert resp.tid == entdaa_tid
    assert resp.err_status == ErrorStatus.ADDRESS_HEADER, f"ENTDAA status {resp.err_status!r}"
    assert resp.data_length == 0
    assert hdr_exit_seen, "No HDR exit requested after the NACK on the broadcast header"

    cocotb.start_soon(serve_fmt_done(dut))
    resp = await wait_for_response(dut, tb, "the write queued behind the NACKed ENTDAA")
    assert resp.tid == write_tid
    assert resp.err_status == ErrorStatus.SUCCESS, f"Queued write status {resp.err_status!r}"


ENTDAA_CASES = [(1, 0), (2, 0), (2, 9), (3, 0), (3, 12), (14, 0), (14, DAT_DEPTH - 14)]

factory = TestFactory(entdaa_assigns_each_target_its_own_dat_address)
factory.add_option(("target_count", "first_dat_index"), ENTDAA_CASES)
factory.generate_tests()

test_entdaa_without_header_ack_responds_and_recovers = cocotb.test()(
    entdaa_without_header_ack_responds_and_recovers
)
