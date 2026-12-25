// Standalone Wishbone B4 banked OpenRAM wrapper for SkyWater 130nm.
// Lint-clean across Verilator 5.x, Yosys, and Icarus Verilog 11+.
module accel_sram_bank_wb #(
  parameter SRAM_BANKS = 2
) (
`ifdef USE_POWER_PINS
  inout         vccd1,
  inout         vssd1,
`endif
  input         clk,
  input         rst,
  input         wb_cyc_i,
  input         wb_stb_i,
  input         wb_we_i,
  input  [31:0] wb_adr_i,
  input  [31:0] wb_dat_i,
  input  [3:0]  wb_sel_i,
  output [31:0] wb_dat_o,
  output reg    wb_ack_o,
  input  [7:0]  acc_raddr_i,
  input  [1:0]  acc_bank_i,
  input         acc_ren_i,
  output [31:0] acc_rdata_o
);
  localparam ADDR_W = 8;
  localparam BANK_W = (SRAM_BANKS > 1) ? $clog2(SRAM_BANKS) : 1;

  wire wb_req = wb_cyc_i & wb_stb_i;
  wire [ADDR_W-1:0] wb_word_adr = wb_adr_i[ADDR_W+1:2];
  wire [1:0] wb_bank_sel = (SRAM_BANKS > 1) ? wb_adr_i[ADDR_W+3:ADDR_W+2] : 2'd0;
  wire _unused_adr = &{1'b0, wb_adr_i[31:12], wb_adr_i[1:0]};

  wire [31:0] bank_dout0 [0:SRAM_BANKS-1];
  wire [31:0] bank_dout1 [0:SRAM_BANKS-1];
  reg  [1:0]  wb_bank_q;
  reg  [1:0]  acc_bank_q;

  wire [BANK_W-1:0] wb_bank_idx  = wb_bank_q[BANK_W-1:0];
  wire [BANK_W-1:0] acc_bank_idx = acc_bank_q[BANK_W-1:0];

  wire hit0_0 = wb_req && !wb_ack_o && (wb_bank_sel == 2'd0);
  wire hit1_0 = acc_ren_i && (acc_bank_i == 2'd0);
  sky130_sram_1kbyte_1rw1r_32x256_8 u_sram_0 (
`ifdef USE_POWER_PINS
    .vccd1(vccd1), .vssd1(vssd1),
`endif
    .clk0(clk), .csb0(~hit0_0), .web0(~wb_we_i), .wmask0(wb_sel_i),
    .addr0(wb_word_adr), .din0(wb_dat_i), .dout0(bank_dout0[0]),
    .clk1(clk), .csb1(~hit1_0), .addr1(acc_raddr_i), .dout1(bank_dout1[0])
  );

  generate
    if (SRAM_BANKS > 1) begin : g_b1
      wire hit0_1 = wb_req && !wb_ack_o && (wb_bank_sel == 2'd1);
      wire hit1_1 = acc_ren_i && (acc_bank_i == 2'd1);
      sky130_sram_1kbyte_1rw1r_32x256_8 u_sram_1 (
`ifdef USE_POWER_PINS
        .vccd1(vccd1), .vssd1(vssd1),
`endif
        .clk0(clk), .csb0(~hit0_1), .web0(~wb_we_i), .wmask0(wb_sel_i),
        .addr0(wb_word_adr), .din0(wb_dat_i), .dout0(bank_dout0[1]),
        .clk1(clk), .csb1(~hit1_1), .addr1(acc_raddr_i), .dout1(bank_dout1[1])
      );
    end
    if (SRAM_BANKS > 2) begin : g_b2
      wire hit0_2 = wb_req && !wb_ack_o && (wb_bank_sel == 2'd2);
      wire hit1_2 = acc_ren_i && (acc_bank_i == 2'd2);
      sky130_sram_1kbyte_1rw1r_32x256_8 u_sram_2 (
`ifdef USE_POWER_PINS
        .vccd1(vccd1), .vssd1(vssd1),
`endif
        .clk0(clk), .csb0(~hit0_2), .web0(~wb_we_i), .wmask0(wb_sel_i),
        .addr0(wb_word_adr), .din0(wb_dat_i), .dout0(bank_dout0[2]),
        .clk1(clk), .csb1(~hit1_2), .addr1(acc_raddr_i), .dout1(bank_dout1[2])
      );
    end
    if (SRAM_BANKS > 3) begin : g_b3
      wire hit0_3 = wb_req && !wb_ack_o && (wb_bank_sel == 2'd3);
      wire hit1_3 = acc_ren_i && (acc_bank_i == 2'd3);
      sky130_sram_1kbyte_1rw1r_32x256_8 u_sram_3 (
`ifdef USE_POWER_PINS
        .vccd1(vccd1), .vssd1(vssd1),
`endif
        .clk0(clk), .csb0(~hit0_3), .web0(~wb_we_i), .wmask0(wb_sel_i),
        .addr0(wb_word_adr), .din0(wb_dat_i), .dout0(bank_dout0[3]),
        .clk1(clk), .csb1(~hit1_3), .addr1(acc_raddr_i), .dout1(bank_dout1[3])
      );
    end
  endgenerate

  always @(posedge clk) begin
    if (rst) begin
      wb_ack_o   <= 1'b0;
      wb_bank_q  <= 2'd0;
      acc_bank_q <= 2'd0;
    end else begin
      wb_ack_o <= 1'b0;
      if (wb_req && !wb_ack_o) begin
        wb_ack_o  <= 1'b1;
        wb_bank_q <= wb_bank_sel;
      end
      if (acc_ren_i) begin
        acc_bank_q <= acc_bank_i;
      end
    end
  end

  assign wb_dat_o    = ({30'b0, wb_bank_q} < SRAM_BANKS)  ? bank_dout0[wb_bank_idx]  : 32'd0;
  assign acc_rdata_o = ({30'b0, acc_bank_q} < SRAM_BANKS) ? bank_dout1[acc_bank_idx] : 32'd0;
endmodule
