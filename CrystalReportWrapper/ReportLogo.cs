// ============================================================================
// CrystalReportWrapper - ReportLogo.cs
//
// Puts the company logo on a report at render time.
//
// None of the legacy .rpt files carries a picture: no PictureObject,
// BlobFieldObject or OleObject in any of them (checked 2026-12-04 with
// ReportDefinition.ReportObjects), and the company table has no image
// column. So the logo is added here, to the loaded report in memory only -
// the .rpt on disk is never changed.
//
// How Crystal does logos, and why this way:
//   * Designer: Insert > Picture embeds a static image in the .rpt. Needs
//     the Crystal Reports designer, and every .rpt edited by hand.
//   * A BLOB field (an image column bound to a BlobFieldObject). Needs a
//     bytea column, a query change per report, and the designer to place it.
//   * A picture whose Graphic Location formula names a file. Needs a
//     picture object in the .rpt already, so the designer again.
//   * The Report Application Server (RAS) object model behind
//     ReportDocument.ReportClientDocument can import a picture into a
//     loaded report: ReportObjectController.ImportPicture(file, section,
//     left, top). Works in the runtime alone - no designer, no .rpt edits,
//     one image file for every report. That is what this file does.
//
// As in ReportColors.cs the RAS part is late-bound (`dynamic`): the RAS
// assemblies come from the Crystal runtime's GAC install, nothing new is
// referenced at build time.
//
// Where the logo goes is the caller's choice, per report: which section
// (by the Engine's section name, e.g. "Section2" - see
//     CrystalReportWrapper.exe --report <file.rpt> --inspect-layout
// ) and the left/top/width/height in twips (1440 per inch). Height 0 keeps
// the image's own aspect ratio. report_service.py reads the placements from
// config/report_logos.json and sends them in the request.
//
// A logo that cannot be added (file missing, unknown section, RAS error) is
// reported on stderr and the report renders without it: a missing logo is
// better than a missing order.
// ============================================================================

using System;
using System.Collections;
using System.IO;
using System.Reflection;
using CrystalDecisions.CrystalReports.Engine;

namespace CrystalReportWrapper
{
    /// <summary>One logo placement, as sent in the request's "logo" object.</summary>
    internal sealed class LogoPlacement
    {
        public string Path;
        public string Section;
        public int Left;
        public int Top;
        public int Width;   // 0 = the image's own width
        public int Height;  // 0 = keep the aspect ratio
    }

    internal static class ReportLogo
    {
        /// <summary>
        /// Adds the picture to the main report. Never throws: failures are
        /// written to stderr and the report renders without a logo.
        /// Returns whether the logo was added.
        /// </summary>
        internal static bool Apply(ReportDocument report, LogoPlacement logo)
        {
            if (logo == null)
            {
                return false;
            }
            try
            {
                AddPicture(report, logo);
                return true;
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine("Logo not added: " + Program.FlattenExceptionChain(ex));
                return false;
            }
        }

        private static void AddPicture(ReportDocument report, LogoPlacement logo)
        {
            if (string.IsNullOrWhiteSpace(logo.Path) || !File.Exists(logo.Path))
            {
                throw new FileNotFoundException("logo image not found: " + logo.Path);
            }
            if (string.IsNullOrWhiteSpace(logo.Section))
            {
                throw new ArgumentException("logo placement names no section");
            }

            PropertyInfo rcdProperty = typeof(ReportDocument).GetProperty("ReportClientDocument");
            dynamic rcd = rcdProperty.GetValue(report, null);
            dynamic defController = rcd.ReportDefController;
            dynamic section = FindSection(defController.ReportDefinition, logo.Section);
            dynamic objects = defController.ReportObjectController;

            dynamic picture = objects.ImportPicture(logo.Path, section, logo.Left, logo.Top);

            int width = (int)picture.Width;
            int height = (int)picture.Height;
            int wantWidth = logo.Width > 0 ? logo.Width : width;
            int wantHeight = logo.Height > 0
                ? logo.Height
                : (width > 0 ? (int)Math.Round((double)height * wantWidth / width) : height);
            if (wantWidth != width || wantHeight != height)
            {
                dynamic resized = picture.Clone(true);
                resized.Width = wantWidth;
                resized.Height = wantHeight;
                objects.Modify(picture, resized);
            }
            Console.Error.WriteLine(
                "Logo: " + System.IO.Path.GetFileName(logo.Path) + " in " + logo.Section +
                " at " + logo.Left + "," + logo.Top + " size " + wantWidth + "x" + wantHeight + " twips");
        }

        /// <summary>
        /// The RAS section whose Name matches the Engine's section name (case
        /// ignored). RAS ReportDefinition.Areas lists every area, group
        /// headers and footers included (ReportColors.Areas' named members -
        /// PageHeaderArea, DetailArea, ... - don't reach the group ones);
        /// that list is the fallback for a runtime without Areas.
        /// </summary>
        private static object FindSection(dynamic definition, string name)
        {
            IEnumerable areas;
            try
            {
                areas = (IEnumerable)definition.Areas;
            }
            catch (Exception)
            {
                areas = ReportColors.Areas(definition);
            }
            foreach (dynamic area in areas)
            {
                foreach (dynamic section in (IEnumerable)area.Sections)
                {
                    if (string.Equals((string)section.Name, name, StringComparison.OrdinalIgnoreCase))
                    {
                        return section;
                    }
                }
            }
            throw new ArgumentException("the report has no section named '" + name + "'");
        }
    }
}
