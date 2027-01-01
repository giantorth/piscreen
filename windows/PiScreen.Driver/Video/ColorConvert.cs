using System;
using System.Threading.Tasks;

namespace PiScreen.Video
{
    public sealed class I420Frame
    {
        public readonly int Width, Height, StrideY, StrideC;
        public readonly byte[] Y, U, V;

        public I420Frame(int width, int height)
        {
            Width = width;
            Height = height;
            StrideY = width;
            StrideC = width / 2;
            Y = new byte[width * height];
            U = new byte[StrideC * (height / 2)];
            V = new byte[StrideC * (height / 2)];
        }
    }

    public static unsafe class ColorConvert
    {
        /// <summary>
        /// BGRA → I420, BT.601 limited range (what H.264 decoders assume when the stream has no VUI
        /// colour info, which OpenH264 doesn't write). Chroma is the 2x2 average. Alpha is ignored:
        /// SimHub's buffer is opaque premultiplied BGRA.
        /// <paramref name="width"/>, <paramref name="height"/> and <paramref name="stride"/> describe the
        /// source. <paramref name="rotation"/> (0, 90, 180, 270 clockwise, see <see cref="FrameRotation"/>)
        /// turns the picture on the way through; <paramref name="dst"/> must have the rotated size.
        /// </summary>
        public static void BgraToI420(byte[] bgra, int width, int height, int stride, I420Frame dst, int rotation = 0)
        {
            FrameRotation.RotatedSize(width, height, rotation, out int outW, out int outH);
            if (dst.Width != outW || dst.Height != outH)
                throw new ArgumentException($"destination is {dst.Width}x{dst.Height}, expected {outW}x{outH} for a {width}x{height} source rotated {rotation}");

            // The source pixel for output pixel (x, y) is at base + x * stepX + y * stepY bytes. A 2x2 output
            // block is always a 2x2 source block (sides are even), so chroma averaging doesn't change.
            int origin, stepX, stepY;
            switch (rotation)
            {
                case 90: origin = (height - 1) * stride; stepX = -stride; stepY = 4; break;
                case 180: origin = (height - 1) * stride + (width - 1) * 4; stepX = -4; stepY = -stride; break;
                case 270: origin = (width - 1) * 4; stepX = stride; stepY = -4; break;
                default: origin = 0; stepX = 4; stepY = stride; break;
            }

            int chromaRows = outH / 2;
            // Split by chroma row pairs; ~4 bands keeps it well under 1 ms at 800x480 without much overhead.
            int bands = Math.Max(1, Math.Min(Environment.ProcessorCount, 4));
            int perBand = (chromaRows + bands - 1) / bands;
            Parallel.For(0, bands, b =>
            {
                int start = b * perBand, end = Math.Min(chromaRows, start + perBand);
                fixed (byte* src = bgra, py = dst.Y, pu = dst.U, pv = dst.V)
                {
                    for (int cy = start; cy < end; cy++)
                        ConvertRowPair(src, origin, stepX, stepY, outW, cy, py, dst.StrideY, pu, pv, dst.StrideC);
                }
            });
        }

        private static void ConvertRowPair(byte* src, int origin, int stepX, int stepY, int width, int cy,
                                           byte* py, int strideY, byte* pu, byte* pv, int strideC)
        {
            byte* y0 = py + (2 * cy) * strideY;
            byte* y1 = y0 + strideY;
            byte* u = pu + cy * strideC;
            byte* v = pv + cy * strideC;
            int row = origin + 2 * cy * stepY;

            for (int x = 0; x < width; x += 2)
            {
                byte* p00 = src + row + x * stepX;
                byte* p01 = p00 + stepX;
                byte* p10 = p00 + stepY;
                byte* p11 = p01 + stepY;
                int b00 = p00[0], g00 = p00[1], r00 = p00[2];
                int b01 = p01[0], g01 = p01[1], r01 = p01[2];
                int b10 = p10[0], g10 = p10[1], r10 = p10[2];
                int b11 = p11[0], g11 = p11[1], r11 = p11[2];

                y0[x] = (byte)(((66 * r00 + 129 * g00 + 25 * b00 + 128) >> 8) + 16);
                y0[x + 1] = (byte)(((66 * r01 + 129 * g01 + 25 * b01 + 128) >> 8) + 16);
                y1[x] = (byte)(((66 * r10 + 129 * g10 + 25 * b10 + 128) >> 8) + 16);
                y1[x + 1] = (byte)(((66 * r11 + 129 * g11 + 25 * b11 + 128) >> 8) + 16);

                int r = (r00 + r01 + r10 + r11 + 2) >> 2;
                int g = (g00 + g01 + g10 + g11 + 2) >> 2;
                int b = (b00 + b01 + b10 + b11 + 2) >> 2;
                u[x >> 1] = (byte)(((-38 * r - 74 * g + 112 * b + 128) >> 8) + 128);
                v[x >> 1] = (byte)(((112 * r - 94 * g - 18 * b + 128) >> 8) + 128);
            }
        }
    }
}
