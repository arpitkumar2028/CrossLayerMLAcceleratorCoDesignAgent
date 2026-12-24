// Standalone Wishbone B4 banked OpenRAM wrapper for SkyWater 130nm.
// Instantiates `SRAM_BANKS` real `sky130_sram_1kbyte_1rw1r_32x256_8` macros
// named `u_sram_0`, `u_sram_1`, ... matching tools/gen_openlane_cfg.py 1-to-1.
//
// Address map (word-aligned, 256 words per 1KB bank):
//   bank_sel = wb_adr_i[10:10] (for 2 banks) / general slice above word bits
//   word_adr = wb_adr_i[9:2]
//
// Port 0 (RW): Wishbone B4 slave access
// Port 1 (R) : Dedicated read port feeding compute tile weight/activation stream
module accel_sram_bank_wb #(
  parameter SRAM_BANKS = 2
) (
`ifdef USE_POWER_PINS
  inout         vccd1,
  inout         vssd1,
`endif
  input         clk,
  input         rst,
  // Wishbone B4 slave (Port 0 RW)
  input         wb_cyc_i,
  input         wb_stb_i,
  input         wb_we_i,
  input  [31:0] wb_adr_i,
  input  [31:0] wb_dat_i,
  input  [3:0]  wb_sel_i,
  output [31:0] wb_dat_o,
  output reg    wb_ack_o,
  // Accelerator stream read port (Port 1 R)
  input  [7:0]  acc_raddr_i,
  input  [1:0]  acc_bank_i,
  input         acc_ren_i,
  output [31:0] acc_rdata_o
);
  localparam ADDR_W = 8;

  wire wb_req = wb_cyc_i & wb_stb_i;
  wire [ADDR_W-1:0] wb_word_adr = wb_adr_i[ADDR_W+1:2];
  wire [1:0] wb_bank_sel = (SRAM_BANKS > 1) ? wb_adr_i[ADDR_W+3:ADDR_W+2] : 2'd0;

  wire [31:0] bank_dout0 [0:SRAM_BANKS-1];
  wire [31:0] bank_dout1 [0:SRAM_BANKS-1];
  reg  [1:0]  wb_bank_q;
  reg  [1:0]  acc_bank_q;

  genvar b;
  generate
    for (b = 0; b < SRAM_BANKS; b = b + 1) begin : g_bank
      wire hit0 = wb_req && !wb_ack_o && (wb_bank_sel == b[1:0]);
      wire hit1 = acc_ren_i && (acc_bank_i == b[1:0]);

      if (b == 0) begin : g_b0
        sky130_sram_1kbyte_1rw1r_32x256_8 u_sram_0 (
`ifdef USE_POWER_PINS
          .vccd1(vccd1), .vssd1(vssd1),
`endif
          .clk0(clk),
          .csb0(~hit0),
          .web0(~wb_we_i),
          .wmask0(wb_sel_i),
          .addr0(wb_word_adr),
          .din0(wb_dat_i),
          .dout0(bank_dout0[b]),
          .clk1(clk),
          .csb1(~hit1),
          .addr1(acc_raddr_i),
          .dout1(bank_dout1[b])
        );
      end else if (b == 1) begin : g_b1
        sky130_sram_1kbyte_1rw1r_32x256_8 u_sram_1 (
`ifdef USE_POWER_PINS
          .vccd1(vccd1), .vssd1(vssd1),
`endif
          .clk0(clk),
          .csb0(~hit0),
          .web0(~wb_we_i),
          .wmask0(wb_sel_i),
          .addr0(wb_word_adr),
          .din0(wb_dat_i),
          .dout0(bank_dout0[b]),
          .clk1(clk),
          .csb1(~hit1),
          .addr1(acc_raddr_i),
          .dout1(bank_dout1[b])
        );
      end else if (b == 2) begin : g_b2
        sky130_sram_1kbyte_1rw1r_32x256_8 u_sram_2 (
`ifdef USE_POWER_PINS
          .vccd1(vccd1), .vssd1(vssd1),
`endif
          .clk0(clk),
          .csb0(~hit0),
          .web0(~wb_we_i),
          .wmask0(wb_sel_i),
          .addr0(wb_word_adr),
          .din0(wb_dat_i),
          .dout0(bank_dout0[b]),
          .clk1(clk),
          .csb1(~hit1),
          .addr1(acc_raddr_i),
          .dout1(bank_dout1[b])
        );
      end else begin : g_b3
        sky130_sram_1kbyte_1rw1r_32x256_8 u_sram_3 (
`ifdef USE_POWER_PINS
          .vccd1(vccd1), .vssd1(vssd1),
`endif
          .clk0(clk),
          .csb0(~hit0),
          .web0(~wb_we_i),
          .wmask0(wb_sel_i),
          .addr0(wb_word_adr),
          .din0(wb_dat_i),
          .dout0(bank_dout0[b]),
          .clk1(clk),
          .csb1(~hit1),
          .addr1(acc_raddr_i),
          .dout1(bank_dout1[b])
        );
      end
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

  assign wb_dat_o    = (wb_bank_q < SRAM_BANKS) ? bank_dout0[wb_bank_q] : 32'd0;
  assign acc_rdata_o = (acc_bank_q < SRAM_BANKS) ? bank_dout1[acc_bank_q] : 32'd0;
endmodule
