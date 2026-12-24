`timescale 1ns/1ps
module tb_sram_bank;
  localparam BANKS = 2;

  reg clk = 1'b0;
  reg rst = 1'b1;
  always #10 clk = ~clk;

  reg         cyc = 1'b0, stb = 1'b0, we = 1'b0;
  reg  [31:0] adr = 32'd0, dat_w = 32'd0;
  wire [31:0] dat_r;
  wire        ack;

  reg  [7:0]  acc_raddr = 8'd0;
  reg  [1:0]  acc_bank  = 2'd0;
  reg         acc_ren   = 1'b0;
  wire [31:0] acc_rdata;

  accel_sram_bank_wb #(.SRAM_BANKS(BANKS)) dut (
    .clk(clk), .rst(rst),
    .wb_cyc_i(cyc), .wb_stb_i(stb), .wb_we_i(we),
    .wb_adr_i(adr), .wb_dat_i(dat_w), .wb_sel_i(4'hF),
    .wb_dat_o(dat_r), .wb_ack_o(ack),
    .acc_raddr_i(acc_raddr), .acc_bank_i(acc_bank),
    .acc_ren_i(acc_ren), .acc_rdata_o(acc_rdata)
  );

  integer checks = 0;
  integer errors = 0;
  reg [31:0] rd;

  task wb_write(input [31:0] a, input [31:0] d);
    begin
      @(negedge clk);
      adr = a; dat_w = d; we = 1'b1; cyc = 1'b1; stb = 1'b1;
      @(posedge clk);
      #5;
      @(negedge clk);
      cyc = 1'b0; stb = 1'b0; we = 1'b0;
    end
  endtask

  task wb_read(input [31:0] a, input [31:0] expected);
    begin
      @(negedge clk);
      adr = a; we = 1'b0; cyc = 1'b1; stb = 1'b1;
      @(posedge clk);
      #5;
      rd = dat_r;
      @(negedge clk);
      cyc = 1'b0; stb = 1'b0;
      checks = checks + 1;
      if (rd !== expected) begin
        errors = errors + 1;
        $display("WB MISMATCH addr=%08h got=%08h exp=%08h", a, rd, expected);
      end
    end
  endtask

  task acc_read(input [1:0] bank, input [7:0] waddr, input [31:0] expected);
    begin
      @(negedge clk);
      acc_bank = bank; acc_raddr = waddr; acc_ren = 1'b1;
      @(posedge clk);
      #5;
      rd = acc_rdata;
      @(negedge clk);
      acc_ren = 1'b0;
      checks = checks + 1;
      if (rd !== expected) begin
        errors = errors + 1;
        $display("ACC MISMATCH bank=%0d waddr=%0d got=%08h exp=%08h", bank, waddr, rd, expected);
      end
    end
  endtask

  initial begin
    repeat (3) @(negedge clk);
    rst = 1'b0;

    // Write distinct patterns to bank 0 (base 0x000) and bank 1 (base 0x400)
    wb_write(32'h0000_0004, 32'hA5A5_1234);
    wb_write(32'h0000_0008, 32'hDEAD_BEEF);
    wb_write(32'h0000_0404, 32'hCAFE_BABE);
    wb_write(32'h0000_0408, 32'h1234_5678);

    // Verify Wishbone Port-0 readback
    wb_read(32'h0000_0004, 32'hA5A5_1234);
    wb_read(32'h0000_0008, 32'hDEAD_BEEF);
    wb_read(32'h0000_0404, 32'hCAFE_BABE);
    wb_read(32'h0000_0408, 32'h1234_5678);

    // Verify dedicated Accelerator Port-1 readback across both banks
    acc_read(2'd0, 8'd1, 32'hA5A5_1234);
    acc_read(2'd0, 8'd2, 32'hDEAD_BEEF);
    acc_read(2'd1, 8'd1, 32'hCAFE_BABE);
    acc_read(2'd1, 8'd2, 32'h1234_5678);

    $display("SUMMARY: %0d checks total, %0d errors total", checks, errors);
    if (errors == 0)
      $display("PASS (IMPL=0): accel_sram_bank_wb matched across 2 OpenRAM banks");
    else
      $display("FAIL (IMPL=0): %0d errors", errors);
    $finish;
  end
endmodule
