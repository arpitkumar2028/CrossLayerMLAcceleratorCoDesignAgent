// Standalone parameterized ML accelerator tile with Wishbone B4 slave interface.
// Original RTL for CrossLayerMLAcceleratorCoDesignAgent (zero external deps).
//
// Parameters (cross-layer co-design knobs):
//   PRECISION_BITS : 1 (BNN), 4 (INT4), or 8 (INT8)
//   NUM_LANES      : parallel output neurons (e.g., 4, 8, 16)
//   VEC_LEN        : dot-product vector length (e.g., 8, 16, 32)
//   ARCH_SEL       : 0 = serial (1 MAC/lane, VEC_LEN cycles)
//                    1 = parallel combinational tree (VEC_LEN MACs/lane, 1 cycle)
//                    2 = pipelined (registered products + adder, 2 cycles)
//
// Register map (byte offsets):
//   0x00 CTRL      W   bit0 = start, bit1 = clear done
//   0x04 STATUS    R   bit0 = done, bit1 = busy
//   0x08 CYCLES    R   cycle count of last completed inference
//   0x10 ACT_IDX   W/R element index for activation write
//   0x14 ACT_DATA  W   write activation element [PRECISION_BITS-1:0]
//   0x18 W_LANE    W/R target output lane index
//   0x1C W_IDX     W/R target element index within lane
//   0x20 W_DATA    W   write weight element [PRECISION_BITS-1:0]
//   0x24 OUT_LANE  W/R lane index to read from OUT_DATA
//   0x28 OUT_DATA  R   32-bit sign-extended accumulator output for OUT_LANE
module accel_tile_wb #(
  parameter PRECISION_BITS = 4,
  parameter NUM_LANES      = 8,
  parameter VEC_LEN        = 16,
  parameter ARCH_SEL       = 1,
  parameter ACC_BITS       = 24
) (
  input             clk,
  input             rst,
  input             wb_cyc_i,
  input             wb_stb_i,
  input             wb_we_i,
  input      [31:0] wb_adr_i,
  input      [31:0] wb_dat_i,
  input      [3:0]  wb_sel_i,
  output reg [31:0] wb_dat_o,
  output reg        wb_ack_o
);
  localparam PROD_BITS = 16;

  reg [PRECISION_BITS-1:0] act_mem [0:VEC_LEN-1];
  reg [PRECISION_BITS-1:0] w_mem   [0:NUM_LANES*VEC_LEN-1];
  reg signed [ACC_BITS-1:0] out_mem [0:NUM_LANES-1];

  reg [7:0]  act_idx;
  reg [7:0]  w_lane;
  reg [7:0]  w_idx;
  reg [7:0]  out_lane;

  reg        busy;
  reg        done;
  reg [15:0] cyc_cnt;
  reg [15:0] last_cycles;
  reg [7:0]  step_idx;
  reg        pipe_valid;

  wire sel = wb_cyc_i & wb_stb_i;
  wire [7:0] adr = wb_adr_i[7:0];
  wire [31:0] out_ext = {{(32-ACC_BITS){out_mem[out_lane][ACC_BITS-1]}}, out_mem[out_lane]};

  // Consume unused bus upper bits cleanly (lint hygiene, no behavioral change)
  wire _unused_wb = &{1'b0, wb_adr_i[31:8], wb_dat_i[31:8], wb_sel_i};

  integer il;

  generate
    if (ARCH_SEL == 0) begin : g_arch_ser
      wire signed [PROD_BITS-1:0] ser_prod [0:NUM_LANES-1];
      genvar gl;
      for (gl = 0; gl < NUM_LANES; gl = gl + 1) begin : g_lane
        accel_mac_unit #(.PRECISION_BITS(PRECISION_BITS), .PROD_BITS(PROD_BITS)) u_ser (
          .a(act_mem[step_idx]),
          .w(w_mem[gl * VEC_LEN + step_idx]),
          .prod(ser_prod[gl])
        );
      end

      always @(posedge clk) begin
        wb_ack_o <= 1'b0;
        if (rst) begin
          busy        <= 1'b0;
          done        <= 1'b0;
          pipe_valid  <= 1'b0;
          cyc_cnt     <= 16'd0;
          last_cycles <= 16'd0;
          step_idx    <= 8'd0;
          act_idx     <= 8'd0;
          w_lane      <= 8'd0;
          w_idx       <= 8'd0;
          out_lane    <= 8'd0;
          wb_dat_o    <= 32'd0;
          for (il = 0; il < NUM_LANES; il = il + 1) begin
            out_mem[il] <= {ACC_BITS{1'b0}};
          end
        end else begin
          if (busy) begin
            cyc_cnt <= cyc_cnt + 16'd1;
            for (il = 0; il < NUM_LANES; il = il + 1) begin
              if (step_idx == 8'd0)
                out_mem[il] <= {{(ACC_BITS-PROD_BITS){ser_prod[il][PROD_BITS-1]}}, ser_prod[il]};
              else
                out_mem[il] <= out_mem[il] + {{(ACC_BITS-PROD_BITS){ser_prod[il][PROD_BITS-1]}}, ser_prod[il]};
            end
            if (step_idx == VEC_LEN - 1) begin
              busy        <= 1'b0;
              done        <= 1'b1;
              last_cycles <= cyc_cnt + 16'd1;
              step_idx    <= 8'd0;
            end else begin
              step_idx <= step_idx + 8'd1;
            end
          end

          if (sel && !wb_ack_o) begin
            wb_ack_o <= 1'b1;
            if (wb_we_i) begin
              case (adr)
                8'h00: begin
                  if (wb_dat_i[1]) done <= 1'b0;
                  if (wb_dat_i[0] && !busy) begin
                    busy       <= 1'b1;
                    done       <= 1'b0;
                    cyc_cnt    <= 16'd0;
                    step_idx   <= 8'd0;
                    pipe_valid <= 1'b0;
                  end
                end
                8'h10: act_idx <= wb_dat_i[7:0];
                8'h14: if (act_idx < VEC_LEN) act_mem[act_idx] <= wb_dat_i[PRECISION_BITS-1:0];
                8'h18: w_lane <= wb_dat_i[7:0];
                8'h1C: w_idx  <= wb_dat_i[7:0];
                8'h20: if (w_lane < NUM_LANES && w_idx < VEC_LEN) w_mem[w_lane * VEC_LEN + w_idx] <= wb_dat_i[PRECISION_BITS-1:0];
                8'h24: out_lane <= wb_dat_i[7:0];
                default: ;
              endcase
            end else begin
              case (adr)
                8'h04:   wb_dat_o <= {30'b0, busy, done};
                8'h08:   wb_dat_o <= {16'b0, last_cycles};
                8'h10:   wb_dat_o <= {24'b0, act_idx};
                8'h18:   wb_dat_o <= {24'b0, w_lane};
                8'h1C:   wb_dat_o <= {24'b0, w_idx};
                8'h24:   wb_dat_o <= {24'b0, out_lane};
                8'h28:   wb_dat_o <= (out_lane < NUM_LANES) ? out_ext : 32'd0;
                default: wb_dat_o <= 32'd0;
              endcase
            end
          end
        end
      end
    end else if (ARCH_SEL == 1) begin : g_arch_par
      wire signed [PROD_BITS-1:0] par_prod [0:NUM_LANES-1][0:VEC_LEN-1];
      reg  signed [ACC_BITS-1:0]  par_sum  [0:NUM_LANES-1];
      genvar gl, gk;
      for (gl = 0; gl < NUM_LANES; gl = gl + 1) begin : g_lane
        for (gk = 0; gk < VEC_LEN; gk = gk + 1) begin : g_elem
          accel_mac_unit #(.PRECISION_BITS(PRECISION_BITS), .PROD_BITS(PROD_BITS)) u_mac (
            .a(act_mem[gk]),
            .w(w_mem[gl * VEC_LEN + gk]),
            .prod(par_prod[gl][gk])
          );
        end
      end

      integer ik;
      always @(*) begin
        for (il = 0; il < NUM_LANES; il = il + 1) begin
          par_sum[il] = {ACC_BITS{1'b0}};
          for (ik = 0; ik < VEC_LEN; ik = ik + 1) begin
            par_sum[il] = par_sum[il] + {{(ACC_BITS-PROD_BITS){par_prod[il][ik][PROD_BITS-1]}}, par_prod[il][ik]};
          end
        end
      end

      always @(posedge clk) begin
        wb_ack_o <= 1'b0;
        if (rst) begin
          busy        <= 1'b0;
          done        <= 1'b0;
          pipe_valid  <= 1'b0;
          cyc_cnt     <= 16'd0;
          last_cycles <= 16'd0;
          step_idx    <= 8'd0;
          act_idx     <= 8'd0;
          w_lane      <= 8'd0;
          w_idx       <= 8'd0;
          out_lane    <= 8'd0;
          wb_dat_o    <= 32'd0;
          for (il = 0; il < NUM_LANES; il = il + 1) begin
            out_mem[il] <= {ACC_BITS{1'b0}};
          end
        end else begin
          if (busy) begin
            cyc_cnt <= cyc_cnt + 16'd1;
            for (il = 0; il < NUM_LANES; il = il + 1) begin
              out_mem[il] <= par_sum[il];
            end
            busy        <= 1'b0;
            done        <= 1'b1;
            last_cycles <= cyc_cnt + 16'd1;
          end

          if (sel && !wb_ack_o) begin
            wb_ack_o <= 1'b1;
            if (wb_we_i) begin
              case (adr)
                8'h00: begin
                  if (wb_dat_i[1]) done <= 1'b0;
                  if (wb_dat_i[0] && !busy) begin
                    busy       <= 1'b1;
                    done       <= 1'b0;
                    cyc_cnt    <= 16'd0;
                    step_idx   <= 8'd0;
                    pipe_valid <= 1'b0;
                  end
                end
                8'h10: act_idx <= wb_dat_i[7:0];
                8'h14: if (act_idx < VEC_LEN) act_mem[act_idx] <= wb_dat_i[PRECISION_BITS-1:0];
                8'h18: w_lane <= wb_dat_i[7:0];
                8'h1C: w_idx  <= wb_dat_i[7:0];
                8'h20: if (w_lane < NUM_LANES && w_idx < VEC_LEN) w_mem[w_lane * VEC_LEN + w_idx] <= wb_dat_i[PRECISION_BITS-1:0];
                8'h24: out_lane <= wb_dat_i[7:0];
                default: ;
              endcase
            end else begin
              case (adr)
                8'h04:   wb_dat_o <= {30'b0, busy, done};
                8'h08:   wb_dat_o <= {16'b0, last_cycles};
                8'h10:   wb_dat_o <= {24'b0, act_idx};
                8'h18:   wb_dat_o <= {24'b0, w_lane};
                8'h1C:   wb_dat_o <= {24'b0, w_idx};
                8'h24:   wb_dat_o <= {24'b0, out_lane};
                8'h28:   wb_dat_o <= (out_lane < NUM_LANES) ? out_ext : 32'd0;
                default: wb_dat_o <= 32'd0;
              endcase
            end
          end
        end
      end
    end else begin : g_arch_pipe
      wire signed [PROD_BITS-1:0] par_prod  [0:NUM_LANES-1][0:VEC_LEN-1];
      reg  signed [PROD_BITS-1:0] pipe_prod [0:NUM_LANES-1][0:VEC_LEN-1];
      reg  signed [ACC_BITS-1:0]  pipe_sum  [0:NUM_LANES-1];
      genvar gl, gk;
      for (gl = 0; gl < NUM_LANES; gl = gl + 1) begin : g_lane
        for (gk = 0; gk < VEC_LEN; gk = gk + 1) begin : g_elem
          accel_mac_unit #(.PRECISION_BITS(PRECISION_BITS), .PROD_BITS(PROD_BITS)) u_mac (
            .a(act_mem[gk]),
            .w(w_mem[gl * VEC_LEN + gk]),
            .prod(par_prod[gl][gk])
          );
        end
      end

      integer ik;
      always @(*) begin
        for (il = 0; il < NUM_LANES; il = il + 1) begin
          pipe_sum[il] = {ACC_BITS{1'b0}};
          for (ik = 0; ik < VEC_LEN; ik = ik + 1) begin
            pipe_sum[il] = pipe_sum[il] + {{(ACC_BITS-PROD_BITS){pipe_prod[il][ik][PROD_BITS-1]}}, pipe_prod[il][ik]};
          end
        end
      end

      always @(posedge clk) begin
        wb_ack_o <= 1'b0;
        if (rst) begin
          busy        <= 1'b0;
          done        <= 1'b0;
          pipe_valid  <= 1'b0;
          cyc_cnt     <= 16'd0;
          last_cycles <= 16'd0;
          step_idx    <= 8'd0;
          act_idx     <= 8'd0;
          w_lane      <= 8'd0;
          w_idx       <= 8'd0;
          out_lane    <= 8'd0;
          wb_dat_o    <= 32'd0;
          for (il = 0; il < NUM_LANES; il = il + 1) begin
            out_mem[il] <= {ACC_BITS{1'b0}};
          end
        end else begin
          if (busy) begin
            cyc_cnt <= cyc_cnt + 16'd1;
            if (!pipe_valid) begin
              for (il = 0; il < NUM_LANES; il = il + 1) begin
                for (ik = 0; ik < VEC_LEN; ik = ik + 1) begin
                  pipe_prod[il][ik] <= par_prod[il][ik];
                end
              end
              pipe_valid <= 1'b1;
            end else begin
              for (il = 0; il < NUM_LANES; il = il + 1) begin
                out_mem[il] <= pipe_sum[il];
              end
              pipe_valid  <= 1'b0;
              busy        <= 1'b0;
              done        <= 1'b1;
              last_cycles <= cyc_cnt + 16'd1;
            end
          end

          if (sel && !wb_ack_o) begin
            wb_ack_o <= 1'b1;
            if (wb_we_i) begin
              case (adr)
                8'h00: begin
                  if (wb_dat_i[1]) done <= 1'b0;
                  if (wb_dat_i[0] && !busy) begin
                    busy       <= 1'b1;
                    done       <= 1'b0;
                    cyc_cnt    <= 16'd0;
                    step_idx   <= 8'd0;
                    pipe_valid <= 1'b0;
                  end
                end
                8'h10: act_idx <= wb_dat_i[7:0];
                8'h14: if (act_idx < VEC_LEN) act_mem[act_idx] <= wb_dat_i[PRECISION_BITS-1:0];
                8'h18: w_lane <= wb_dat_i[7:0];
                8'h1C: w_idx  <= wb_dat_i[7:0];
                8'h20: if (w_lane < NUM_LANES && w_idx < VEC_LEN) w_mem[w_lane * VEC_LEN + w_idx] <= wb_dat_i[PRECISION_BITS-1:0];
                8'h24: out_lane <= wb_dat_i[7:0];
                default: ;
              endcase
            end else begin
              case (adr)
                8'h04:   wb_dat_o <= {30'b0, busy, done};
                8'h08:   wb_dat_o <= {16'b0, last_cycles};
                8'h10:   wb_dat_o <= {24'b0, act_idx};
                8'h18:   wb_dat_o <= {24'b0, w_lane};
                8'h1C:   wb_dat_o <= {24'b0, w_idx};
                8'h24:   wb_dat_o <= {24'b0, out_lane};
                8'h28:   wb_dat_o <= (out_lane < NUM_LANES) ? out_ext : 32'd0;
                default: wb_dat_o <= 32'd0;
              endcase
            end
          end
        end
      end
    end
  endgenerate
endmodule
