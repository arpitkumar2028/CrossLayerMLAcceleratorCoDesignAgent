// Unified standalone macro-backed ML accelerator subsystem (Wishbone B4).
// Integrates `accel_tile_wb` (parameterized compute tile) + `accel_sram_bank_wb`
// (banked Sky130 OpenRAM macros) behind one clean SoC-ready slave bus interface.
//
// Unified address map (wb_adr_i[12]):
//   0x0000_0000 .. 0x0000_00FF : Compute tile CSRs (CTRL, STATUS, CYCLES, ACT_*, W_*, OUT_*)
//   0x0000_1000 .. 0x0000_1FFF : Banked OpenRAM scratchpad (Port 0 RW)
//                                  bank 0 = 0x1000..0x13FF
//                                  bank 1 = 0x1400..0x17FF (if SRAM_BANKS >= 2)
//   Port 1 (R)                 : Dedicated accelerator stream port (zero Wishbone stall)
module accel_top_wb #(
  parameter PRECISION_BITS = 4,
  parameter NUM_LANES      = 8,
  parameter VEC_LEN        = 16,
  parameter ARCH_SEL       = 1,
  parameter SRAM_BANKS     = 2
) (
`ifdef USE_POWER_PINS
  inout         vccd1,
  inout         vssd1,
`endif
  input         clk,
  input         rst,
  // Unified Wishbone B4 slave interface
  input         wb_cyc_i,
  input         wb_stb_i,
  input         wb_we_i,
  input  [31:0] wb_adr_i,
  input  [31:0] wb_dat_i,
  input  [3:0]  wb_sel_i,
  output [31:0] wb_dat_o,
  output        wb_ack_o,
  // Dedicated Port-1 SRAM stream readback (feeds DMA / tile feeder)
  input  [7:0]  acc_raddr_i,
  input  [1:0]  acc_bank_i,
  input         acc_ren_i,
  output [31:0] acc_rdata_o
);
  wire sel_sram = wb_adr_i[12];
  wire sel_tile = ~wb_adr_i[12];

  wire [31:0] tile_dat_o;
  wire        tile_ack_o;
  wire [31:0] sram_dat_o;
  wire        sram_ack_o;

  accel_tile_wb #(
    .PRECISION_BITS(PRECISION_BITS),
    .NUM_LANES(NUM_LANES),
    .VEC_LEN(VEC_LEN),
    .ARCH_SEL(ARCH_SEL)
  ) u_tile (
    .clk(clk),
    .rst(rst),
    .wb_cyc_i(wb_cyc_i & sel_tile),
    .wb_stb_i(wb_stb_i & sel_tile),
    .wb_we_i(wb_we_i),
    .wb_adr_i(wb_adr_i),
    .wb_dat_i(wb_dat_i),
    .wb_sel_i(wb_sel_i),
    .wb_dat_o(tile_dat_o),
    .wb_ack_o(tile_ack_o)
  );

  accel_sram_bank_wb #(
    .SRAM_BANKS(SRAM_BANKS)
  ) u_sram (
`ifdef USE_POWER_PINS
    .vccd1(vccd1),
    .vssd1(vssd1),
`endif
    .clk(clk),
    .rst(rst),
    .wb_cyc_i(wb_cyc_i & sel_sram),
    .wb_stb_i(wb_stb_i & sel_sram),
    .wb_we_i(wb_we_i),
    .wb_adr_i(wb_adr_i),
    .wb_dat_i(wb_dat_i),
    .wb_sel_i(wb_sel_i),
    .wb_dat_o(sram_dat_o),
    .wb_ack_o(sram_ack_o),
    .acc_raddr_i(acc_raddr_i),
    .acc_bank_i(acc_bank_i),
    .acc_ren_i(acc_ren_i),
    .acc_rdata_o(acc_rdata_o)
  );

  assign wb_dat_o = sel_sram ? sram_dat_o : tile_dat_o;
  assign wb_ack_o = sel_sram ? sram_ack_o : tile_ack_o;
endmodule
