// Standalone parameterized multiply-accumulate / XNOR-popcount element.
// Original RTL for CrossLayerMLAcceleratorCoDesignAgent (zero external deps).
// PRECISION_BITS:
//   1 = bipolar BNN (bit 0 -> -1, bit 1 -> +1)
//   4 = signed two's-complement INT4
//   8 = signed two's-complement INT8
module accel_mac_unit #(
  parameter PRECISION_BITS = 4,
  parameter PROD_BITS      = 16
) (
  input  [PRECISION_BITS-1:0] a,
  input  [PRECISION_BITS-1:0] w,
  output reg signed [PROD_BITS-1:0] prod
);
  generate
    if (PRECISION_BITS == 1) begin : g_bnn
      always @(*) begin
        prod = (a[0] == w[0]) ? 16'sd1 : -16'sd1;
      end
    end else begin : g_int
      wire signed [PRECISION_BITS-1:0] sa = a;
      wire signed [PRECISION_BITS-1:0] sw = w;
      always @(*) begin
        prod = sa * sw;
      end
    end
  endgenerate
endmodule
