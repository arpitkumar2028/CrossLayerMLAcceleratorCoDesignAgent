`timescale 1ns/1ps
module tb_accel_top;
  localparam P = 1;
  localparam L = 4;
  localparam V = 8;
  localparam A = 1;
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

  accel_top_wb #(
    .PRECISION_BITS(P),
    .NUM_LANES(L),
    .VEC_LEN(V),
    .ARCH_SEL(A),
    .SRAM_BANKS(BANKS)
  ) dut (
    .clk(clk), .rst(rst),
    .wb_cyc_i(cyc), .wb_stb_i(stb), .wb_we_i(we),
    .wb_adr_i(adr), .wb_dat_i(dat_w), .wb_sel_i(4'hF),
    .wb_dat_o(dat_r), .wb_ack_o(ack),
    .acc_raddr_i(acc_raddr), .acc_bank_i(acc_bank),
    .acc_ren_i(acc_ren), .acc_rdata_o(acc_rdata)
  );

  integer checks = 0;
  integer errors = 0;
  integer ln, k, tmo;
  reg [31:0] rd;

  task wb_write(input [31:0] a, input [31:0] d);
    begin
      @(negedge clk);
      adr = a; dat_w = d; we = 1'b1; cyc = 1'b1; stb = 1'b1;
      @(posedge clk);
      @(negedge clk);
      cyc = 1'b0; stb = 1'b0; we = 1'b0;
    end
  endtask

  task wb_read(input [31:0] a);
    begin
      @(negedge clk);
      adr = a; we = 1'b0; cyc = 1'b1; stb = 1'b1;
      @(posedge clk);
      @(negedge clk);
      #5;
      rd = dat_r;
      cyc = 1'b0; stb = 1'b0;
    end
  endtask

  task acc_read(input [1:0] bank, input [7:0] waddr, input [31:0] exp_val);
    begin
      @(negedge clk);
      acc_bank = bank; acc_raddr = waddr; acc_ren = 1'b1;
      @(posedge clk);
      @(negedge clk);
      #5;
      acc_ren = 1'b0;
      checks = checks + 1;
      if (acc_rdata !== exp_val) begin
        errors = errors + 1;
        $display("SRAM PORT1 MISMATCH bank=%0d addr=%0d got=%08h exp=%08h", bank, waddr, acc_rdata, exp_val);
      end
    end
  endtask

  initial begin
    repeat (4) @(negedge clk);
    rst = 1'b0;

    // 1. Write weights/activations into both OpenRAM banks via Wishbone (base 0x1000)
    wb_write(32'h0000_1004, 32'h0000_00FF); // Bank 0: all +1 BNN activations
    wb_write(32'h0000_1404, 32'h0000_00FF); // Bank 1: all +1 BNN weights
    acc_read(2'd0, 8'd1, 32'h0000_00FF);
    acc_read(2'd1, 8'd1, 32'h0000_00FF);

    // 2. Load unified compute tile (base 0x0000): all activations=1, all weights=1 -> dot=+8 per lane
    for (k = 0; k < V; k = k + 1) begin
      wb_write(32'h0000_0010, k);
      wb_write(32'h0000_0014, 32'h1);
    end
    for (ln = 0; ln < L; ln = ln + 1) begin
      wb_write(32'h0000_0018, ln);
      for (k = 0; k < V; k = k + 1) begin
        wb_write(32'h0000_001C, k);
        wb_write(32'h0000_0020, (ln == 0) ? 32'h1 : 32'h0); // lane 0 = +8, others = -8
      end
    end

    // 3. Start compute & poll done
    wb_write(32'h0000_0000, 32'h1);
    tmo = 0; rd = 32'd0;
    while (!rd[0] && tmo < 40) begin
      wb_read(32'h0000_0004);
      tmo = tmo + 1;
    end
    if (tmo >= 40) begin
      errors = errors + 1;
      $display("TIMEOUT waiting for accel_top_wb done");
    end

    // 4. Verify outputs for all 4 lanes
    for (ln = 0; ln < L; ln = ln + 1) begin
      wb_write(32'h0000_0024, ln);
      wb_read(32'h0000_0028);
      checks = checks + 1;
      if (ln == 0 && rd !== 32'd8) begin
        errors = errors + 1;
        $display("TILE MISMATCH lane=0 got=%08h exp=00000008", rd);
      end
      if (ln != 0 && rd !== 32'hFFFF_FFF8) begin
        errors = errors + 1;
        $display("TILE MISMATCH lane=%0d got=%08h exp=fffffff8", ln, rd);
      end
    end

    $display("SUMMARY: %0d checks total, %0d errors total", checks, errors);
    if (errors == 0)
      $display("PASS (IMPL=1): accel_top_wb unified compute + 2x OpenRAM verified");
    else
      $display("FAIL (IMPL=1): %0d errors", errors);
    $finish;
  end
endmodule
