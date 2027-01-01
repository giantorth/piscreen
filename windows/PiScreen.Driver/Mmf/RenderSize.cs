using System;

namespace PiScreen.Mmf
{
    /// <summary>
    /// What size the driver can ask SimHub to render. The limit is SimHub's shared render buffer
    /// (<see cref="RenderBuffer.MaxBytes"/>), so it's a pixel budget rather than a per-side limit:
    /// 480x1920 fits even though 1920 is taller than 1080.
    /// </summary>
    public static class RenderSize
    {
        public const int MinDimension = 64;
        /// <summary>Per-side cap, about where H.264 levels stop (and well past any real panel).</summary>
        public const int MaxDimension = 4096;
        public const int MaxPixels = RenderBuffer.MaxBytes / 4;

        /// <summary>
        /// The nearest size SimHub can render: even sides (4:2:0 chroma), at least
        /// <see cref="MinDimension"/>, at most <see cref="MaxDimension"/> and <see cref="MaxPixels"/>.
        /// A size that is too big is scaled down, keeping its aspect ratio; one that already fits comes
        /// back unchanged (apart from rounding odd sides down).
        /// </summary>
        public static void Fit(int width, int height, out int fitWidth, out int fitHeight)
        {
            double w = Math.Max(1, width), h = Math.Max(1, height);
            double k = Math.Min(1.0, (double)MaxDimension / Math.Max(w, h));
            k = Math.Min(k, Math.Sqrt((double)MaxPixels / (w * h)));
            fitWidth = Math.Max(MinDimension, (int)(w * k) & ~1);
            fitHeight = Math.Max(MinDimension, (int)(h * k) & ~1);
        }
    }
}
