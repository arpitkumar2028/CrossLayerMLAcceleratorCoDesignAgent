`timescale 1ns/1ps
`ifndef PRECISION_BITS
`define PRECISION_BITS 4
`endif
`ifndef NUM_LANES
`define NUM_LANES 8
`endif
`ifndef VEC_LEN
`define VEC_LEN 16
`endif
`ifndef ARCH_SEL
`define ARCH_SEL 1
`endif
`ifndef NUM_TESTS
`define NUM_TESTS 8
`endif

module tb_accel_tile;
  localparam P = `PRECISION_BITS;
  localparam L = `NUM_LANES;
  localparam V = `VEC_LEN;
  localparam A = `ARCH_SEL;
  localparam T = `NUM_TESTS;

  reg clk = 1'b0;
  reg rst = 1'b1;
  always #5 clk = ~clk;

  reg         cyc = 1'b0, stb = 1'b0, we = 1'b0;
  reg  [31:0] adr = 32'd0, dat_w = 32'd0;
  wire [31:0] dat_r;
  wire        ack;

  accel_tile_wb #(
    .PRECISION_BITS(P),
    .NUM_LANES(L),
    .VEC_LEN(V),
    .ARCH_SEL(A)
  ) dut (
    .clk(clk), .rst(rst),
    .wb_cyc_i(cyc), .wb_stb_i(stb), .wb_we_i(we),
    .wb_adr_i(adr), .wb_dat_i(dat_w), .wb_sel_i(4'hF),
    .wb_dat_o(dat_r), .wb_ack_o(ack)
  );

  reg [7:0]  w_buf   [0:L*V-1];
  reg [7:0]  act_buf [0:T*V-1];
  reg [31:0] exp_buf [0:T*L-1];
  reg [31:0] rd;
  reg [31:0] cycles;
  integer t, ln, k, tmo, checks, errors;

  task wb_write(input [31:0] a, input [31:0] d);
    begin
      @(negedge clk);
      adr = a; dat_w = d; we = 1'b1; cyc = 1'b1; stb = 1'b1;
      @(negedge clk);
      while (!ack) @(negedge clk);
      cyc = 1'b0; stb = 1'b0; we = 1'b0;
    end
  endtask

  task wb_read(input [31:0] a);
    begin
      @(negedge clk);
      adr = a; we = 1'b0; cyc = 1'b1; stb = 1'b1;
      @(negedge clk);
      while (!ack) @(negedge clk);
      rd = dat_r;
      cyc = 1'b0; stb = 1'b0;
    end
  endtask

  initial begin
    checks = 0;
    errors = 0;
    cycles = 0;
    $readmemh("weights.hex",     w_buf);
    $readmemh("activations.hex", act_buf);
    $readmemh("expected.hex",    exp_buf);

    repeat (4) @(negedge clk);
    rst = 1'b0;

    // Reset status check
    wb_read(32'h04);
    checks = checks + 1;
    if (rd[1:0] !== 2'b00) begin
      errors = errors + 1;
      $display("ERROR: status after reset = %b", rd[1:0]);
    end

    // Load weights via Wishbone
    for (ln = 0; ln < L; ln = ln + 1) begin
      wb_write(32'h18, ln);
      for (k = 0; k < V; k = k + 1) begin
        wb_write(32'h1C, k);
        wb_write(32'h20, {24'b0, w_buf[ln*V + k]});
      end
    end

    // Run T inference vectors and check bit-exactness across all L lanes
    for (t = 0; t < T; t = t + 1) begin
      for (k = 0; k < V; k = k + 1) begin
        wb_write(32'h10, k);
        wb_write(32'h14, {24'b0, act_buf[t*V + k]});
      end

      wb_write(32'h00, 32'h1); // start
      tmo = 0;
      rd = 32'd0;
      while (!rd[0] && tmo < 200) begin
        wb_read(32'h04);
        tmo = tmo + 1;
      end
      if (tmo >= 200) begin
        errors = errors + 1;
        $display("TIMEOUT on test %0d", t);
      end

      wb_read(32'h08);
      cycles = rd;

      for (ln = 0; ln < L; ln = ln + 1) begin
        wb_write(32'h24, ln);
        wb_read(32'h28);
        checks = checks + 1;
        if (rd !== exp_buf[t*L + ln]) begin
          errors = errors + 1;
          if (errors <= 10)
            $display("MISMATCH t=%0d lane=%0d got=%08h exp=%08h", t, ln, rd, exp_buf[t*L + ln]);
        end
      end

      wb_write(32'h00, 32'h2); // clear done
    end

    $display("STATS: impl=%0d precision=%0d lanes=%0d vec=%0d cycles=%0d", A, P, L, V, cycles);
    $display("SUMMARY: %0d checks total, %0d errors total", checks, errors);
    if (errors == 0)
      $display("PASS (IMPL=%0d): accel_tile_wb matched golden model", A);
    else
      $display("FAIL (IMPL=%0d): %0d errors", A, errors);
    $finish;
  end
endmodule
