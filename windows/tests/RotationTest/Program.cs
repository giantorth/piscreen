using System;
using PiScreen.Video;

// Usage: dotnet run --project windows/tests/RotationTest
// Exit code 0 = all checks passed.
//
// "degrees" is how far the picture on the Pi is turned clockwise compared with SimHub's frame:
//   90  -> SimHub's top edge ends up on the Pi's right edge
//   270 -> SimHub's top edge ends up on the Pi's left edge
class Program
{
    static int failures;
    static readonly int[] Rotations = { 0, 90, 180, 270 };

    static void Check(bool ok, string what)
    {
        Console.WriteLine((ok ? "ok   " : "FAIL ") + what);
        if (!ok) failures++;
    }

    // Independent reference: where a source pixel (x, y) of a w x h image lands after a clockwise rotation.
    static void Forward(int degrees, int w, int h, int x, int y, out int dx, out int dy)
    {
        switch (degrees)
        {
            case 0: dx = x; dy = y; break;
            case 90: dx = h - 1 - y; dy = x; break;
            case 180: dx = w - 1 - x; dy = h - 1 - y; break;
            default: dx = y; dy = w - 1 - x; break; // 270
        }
    }

    static byte[] RotateBgra(byte[] src, int w, int h, int degrees, out int rw, out int rh)
    {
        bool swap = degrees == 90 || degrees == 270;
        rw = swap ? h : w;
        rh = swap ? w : h;
        var dst = new byte[rw * rh * 4];
        for (int y = 0; y < h; y++)
            for (int x = 0; x < w; x++)
            {
                Forward(degrees, w, h, x, y, out int dx, out int dy);
                Array.Copy(src, (y * w + x) * 4, dst, (dy * rw + dx) * 4, 4);
            }
        return dst;
    }

    static void RotatedSizes()
    {
        foreach (int d in Rotations)
        {
            FrameRotation.RotatedSize(1920, 480, d, out int w, out int h);
            bool swap = d == 90 || d == 270;
            Check(w == (swap ? 480 : 1920) && h == (swap ? 1920 : 480), $"{d}: 1920x480 -> {w}x{h}");
        }
    }

    // Converting the rotated frame must equal rotating while converting, for noise (every pixel distinct).
    static void ConversionMatchesReference()
    {
        const int w = 48, h = 32;
        var src = new byte[w * h * 4];
        new Random(1234).NextBytes(src);
        foreach (int d in Rotations)
        {
            var reference = RotateBgra(src, w, h, d, out int rw, out int rh);
            var expected = new I420Frame(rw, rh);
            ColorConvert.BgraToI420(reference, rw, rh, rw * 4, expected);
            var actual = new I420Frame(rw, rh);
            ColorConvert.BgraToI420(src, w, h, w * 4, actual, d);
            Check(Same(expected.Y, actual.Y) && Same(expected.U, actual.U) && Same(expected.V, actual.V),
                  $"{d}: convert-while-rotating equals rotate-then-convert ({w}x{h} -> {rw}x{rh})");
        }
    }

    // Pins the direction with a picture a human can reason about: one bright 2x2 block in SimHub's top-left corner.
    static void BrightCornerLandsWhereExpected()
    {
        const int w = 8, h = 4;
        var src = new byte[w * h * 4];
        for (int i = 3; i < src.Length; i += 4) src[i] = 255; // opaque black
        for (int y = 0; y < 2; y++)
            for (int x = 0; x < 2; x++)
                for (int c = 0; c < 3; c++) src[(y * w + x) * 4 + c] = 255;

        // corner order: top-left, top-right, bottom-right, bottom-left, of the picture as the Pi shows it
        int[][] bright = { new[] { 0 }, new[] { 1 }, new[] { 2 }, new[] { 3 } };
        for (int r = 0; r < Rotations.Length; r++)
        {
            int d = Rotations[r];
            FrameRotation.RotatedSize(w, h, d, out int rw, out int rh);
            var yuv = new I420Frame(rw, rh);
            ColorConvert.BgraToI420(src, w, h, w * 4, yuv, d);
            int[] cornerY =
            {
                yuv.Y[0], yuv.Y[rw - 1], yuv.Y[rh * rw - 1], yuv.Y[(rh - 1) * rw],
            };
            bool ok = true;
            for (int c = 0; c < 4; c++) ok &= cornerY[c] == (c == bright[r][0] ? 235 : 16);
            Check(ok, $"{d}: SimHub's top-left lands in corner {new[] { "top-left", "top-right", "bottom-right", "bottom-left" }[r]} of {rw}x{rh} (corner Y {string.Join(",", cornerY)})");
        }
    }

    // A touch on the Pi's picture must hit the SimHub pixel that was drawn there.
    static void TouchHitsTheSamePixel()
    {
        const int w = 8, h = 4;
        foreach (int d in Rotations)
        {
            FrameRotation.RotatedSize(w, h, d, out int rw, out int rh);
            bool ok = true;
            for (int y = 0; y < h; y++)
                for (int x = 0; x < w; x++)
                {
                    Forward(d, w, h, x, y, out int dx, out int dy);
                    FrameRotation.TouchToSource(d, (dx + 0.5) / rw, (dy + 0.5) / rh, out double sx, out double sy);
                    ok &= Math.Abs(sx - (x + 0.5) / w) < 1e-9 && Math.Abs(sy - (y + 0.5) / h) < 1e-9;
                }
            Check(ok, $"{d}: every pixel's touch maps back to the SimHub pixel drawn there");
        }
    }

    static void TouchCorners()
    {
        // Pi's top-right corner shows SimHub's top-left when the picture is turned 90 clockwise.
        FrameRotation.TouchToSource(90, 1, 0, out double x, out double y);
        Check(x == 0 && y == 0, $"90: Pi top-right (1,0) -> SimHub top-left (got {x},{y})");
        // ...and Pi's top-left shows SimHub's bottom-left.
        FrameRotation.TouchToSource(90, 0, 0, out x, out y);
        Check(x == 0 && y == 1, $"90: Pi top-left (0,0) -> SimHub bottom-left (got {x},{y})");
        FrameRotation.TouchToSource(270, 0, 1, out x, out y);
        Check(x == 0 && y == 0, $"270: Pi bottom-left (0,1) -> SimHub top-left (got {x},{y})");
        FrameRotation.TouchToSource(180, 1, 1, out x, out y);
        Check(x == 0 && y == 0, $"180: Pi bottom-right (1,1) -> SimHub top-left (got {x},{y})");
        FrameRotation.TouchToSource(0, 0.25, 0.75, out x, out y);
        Check(x == 0.25 && y == 0.75, $"0: unchanged (got {x},{y})");
    }

    static bool Same(byte[] a, byte[] b)
    {
        if (a.Length != b.Length) return false;
        for (int i = 0; i < a.Length; i++) if (a[i] != b[i]) return false;
        return true;
    }

    static int Main()
    {
        RotatedSizes();
        ConversionMatchesReference();
        BrightCornerLandsWhereExpected();
        TouchHitsTheSamePixel();
        TouchCorners();
        Console.WriteLine(failures == 0 ? "ALL PASS" : failures + " FAILED");
        return failures == 0 ? 0 : 1;
    }
}
