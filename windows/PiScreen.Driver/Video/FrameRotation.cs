using System;

namespace PiScreen.Video
{
    /// <summary>
    /// Rotating the frame SimHub renders before it's encoded, for panels that scan out turned
    /// relative to how they're mounted (a 1920x480 bar whose native mode is 480x1920). <c>degrees</c> is
    /// how far the picture on the Pi is turned clockwise compared with SimHub's: at 90, SimHub's top
    /// edge ends up on the Pi's right edge.
    /// </summary>
    public static class FrameRotation
    {
        public static bool IsValid(int degrees) => degrees == 0 || degrees == 90 || degrees == 180 || degrees == 270;

        /// <summary>True when width and height trade places (90 and 270).</summary>
        public static bool SwapsAxes(int degrees) => degrees == 90 || degrees == 270;

        /// <summary>Size of a <paramref name="width"/> x <paramref name="height"/> frame once rotated.</summary>
        public static void RotatedSize(int width, int height, int degrees, out int rotatedWidth, out int rotatedHeight)
        {
            Require(degrees);
            rotatedWidth = SwapsAxes(degrees) ? height : width;
            rotatedHeight = SwapsAxes(degrees) ? width : height;
        }

        /// <summary>
        /// A point on the rotated picture (0..1 across and down, as the Pi reports touches) → the same
        /// point on SimHub's frame, which is where SimHub needs the touch. Inverse of the pixel rotation.
        /// </summary>
        public static void TouchToSource(int degrees, double x, double y, out double sourceX, out double sourceY)
        {
            Require(degrees);
            switch (degrees)
            {
                case 90: sourceX = y; sourceY = 1 - x; break;
                case 180: sourceX = 1 - x; sourceY = 1 - y; break;
                case 270: sourceX = 1 - y; sourceY = x; break;
                default: sourceX = x; sourceY = y; break;
            }
        }

        private static void Require(int degrees)
        {
            if (!IsValid(degrees)) throw new ArgumentOutOfRangeException(nameof(degrees), degrees, "rotation must be 0, 90, 180 or 270");
        }
    }
}
