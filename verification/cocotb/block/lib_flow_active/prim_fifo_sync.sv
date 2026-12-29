// SPDX-License-Identifier: Apache-2.0

// The queues instantiate the OpenTitan primitive name; this bench maps it onto the
// caliptra_prim copy so it builds without an OpenTitan checkout.
module prim_fifo_sync #(
    parameter int unsigned Width = 16,
    parameter bit Pass = 1'b1,
    parameter int unsigned Depth = 4,
    parameter bit OutputZeroIfEmpty = 1'b1,
    parameter bit Secure = 1'b0,
    parameter int unsigned resetOnClear = 0,
    localparam int DepthW = caliptra_prim_util_pkg::vbits(Depth + 1)
) (
    input clk_i,
    input rst_ni,
    input clr_i,
    input wvalid_i,
    output wready_o,
    input [Width-1:0] wdata_i,
    output rvalid_o,
    input rready_i,
    output [Width-1:0] rdata_o,
    output full_o,
    output [DepthW-1:0] depth_o,
    output err_o
);
  caliptra_prim_fifo_sync #(
      .Width(Width),
      .Pass(Pass),
      .Depth(Depth),
      .OutputZeroIfEmpty(OutputZeroIfEmpty),
      .Secure(Secure),
      .resetOnClear(resetOnClear)
  ) fifo (
      .clk_i,
      .rst_ni,
      .clr_i,
      .wvalid_i,
      .wready_o,
      .wdata_i,
      .rvalid_o,
      .rready_i,
      .rdata_o,
      .full_o,
      .depth_o,
      .err_o
  );
endmodule
