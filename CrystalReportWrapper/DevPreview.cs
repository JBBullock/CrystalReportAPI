// ============================================================================
// DevPreview.cs - developer tools for placing the company logo (ReportLogo.cs).
// NOT part of the report service; reached through DevTools.Run.
//
//   CrystalReportWrapper.exe --report <file.rpt> --inspect-layout
//       One JSON line: every section (name, kind, height, suppressed) with
//       the objects in it and their left/top/width/height in twips - to
//       find a free spot for the logo.
//
//   CrystalReportWrapper.exe --report <file.rpt> --preview <out.pdf>
//                            [--logo <image> --logo-section <name>
//                             --logo-left N --logo-top N --logo-width N
//                             --logo-height N]
//       Renders the report to <out.pdf> with ONE placeholder row per table
//       and placeholder parameter values - no database - so the layout and
//       the logo can be checked by eye. Same load steps as a real render
//       (legacy formulas, colour rules, logo).
//       --repeat N renders it N times in this one process and prints each
//       run's load / patch / bind+export times: run 1 pays the Crystal
//       engine start-up a fresh worker pays on every request, runs 2..N
//       show what a long-lived (warm) worker would pay.
// ============================================================================

using System;
using System.Collections.Generic;
using System.Data;
using System.Globalization;
using System.IO;
using System.Text.Json;
using CrystalDecisions.CrystalReports.Engine;
using CrystalDecisions.Shared;
using CrystalTable = CrystalDecisions.CrystalReports.Engine.Table;
using CrystalField = CrystalDecisions.CrystalReports.Engine.FieldDefinition;

namespace CrystalReportWrapper
{
    internal static class DevPreview
    {
        /// <summary>Handles --inspect-layout / --preview; -1 when neither was asked for.</summary>
        internal static int TryRun(string[] args)
        {
            string reportPath = null, previewOut = null;
            bool layout = false;
            int repeat = 1;
            var logo = new LogoPlacement();
            for (int i = 0; i < args.Length; i++)
            {
                string next = i + 1 < args.Length ? args[i + 1] : null;
                switch (args[i])
                {
                    case "--report": reportPath = next; i++; break;
                    case "--inspect-layout": layout = true; break;
                    case "--preview": previewOut = next; i++; break;
                    case "--logo": logo.Path = next; i++; break;
                    case "--logo-section": logo.Section = next; i++; break;
                    case "--logo-left": logo.Left = Twips(next); i++; break;
                    case "--logo-top": logo.Top = Twips(next); i++; break;
                    case "--logo-width": logo.Width = Twips(next); i++; break;
                    case "--logo-height": logo.Height = Twips(next); i++; break;
                    case "--repeat": repeat = Math.Max(1, Twips(next)); i++; break;
                }
            }
            if (!layout && previewOut == null)
            {
                return -1;
            }
            if (string.IsNullOrEmpty(reportPath) || !File.Exists(reportPath))
            {
                Console.Error.WriteLine("--report <file.rpt> is required and must exist.");
                return 1;
            }
            try
            {
                if (layout)
                {
                    return InspectLayout(reportPath);
                }
                int code = 0;
                for (int run = 1; run <= repeat && code == 0; run++)
                {
                    code = Preview(reportPath, previewOut, logo.Path == null ? null : logo, run);
                }
                return code;
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine("ERROR: " + Program.FlattenExceptionChain(ex));
                return 1;
            }
        }

        private static int Twips(string text)
        {
            return int.Parse(text ?? "0", CultureInfo.InvariantCulture);
        }

        // --------------------------------------------------------------------
        // --inspect-layout
        // --------------------------------------------------------------------

        private static int InspectLayout(string reportPath)
        {
            var sections = new List<Dictionary<string, object>>();
            using (var report = new ReportDocument())
            {
                report.Load(reportPath);
                foreach (Section section in report.ReportDefinition.Sections)
                {
                    var objects = new List<Dictionary<string, object>>();
                    foreach (ReportObject obj in section.ReportObjects)
                    {
                        objects.Add(new Dictionary<string, object>
                        {
                            { "name", obj.Name }, { "kind", obj.Kind.ToString() },
                            { "left", obj.Left }, { "top", obj.Top }, { "width", obj.Width }, { "height", obj.Height },
                            { "text", Describe(obj) },
                        });
                    }
                    sections.Add(new Dictionary<string, object>
                    {
                        { "name", section.Name }, { "kind", section.Kind.ToString() },
                        { "height", section.Height }, { "suppressed", section.SectionFormat.EnableSuppress },
                        { "objects", objects },
                    });
                }
            }
            Console.WriteLine(JsonSerializer.Serialize(new { reportPath, sections }));
            return 0;
        }

        private static string Describe(ReportObject obj)
        {
            if (obj is TextObject text) return text.Text;
            if (obj is FieldObject field) return field.DataSource?.FormulaName ?? string.Empty;
            return string.Empty;
        }

        // --------------------------------------------------------------------
        // --preview
        // --------------------------------------------------------------------

        private static int Preview(string reportPath, string outPath, LogoPlacement logo, int run)
        {
            var clock = System.Diagnostics.Stopwatch.StartNew();
            using (var report = new ReportDocument())
            {
                report.Load(reportPath);
                long loadMs = clock.ElapsedMilliseconds;
                ReportFormulas.ReplaceLegacyFunctions(report);
                ReportColors.ReplaceLegacyColorRules(
                    report, new Dictionary<string, JsonElement>(StringComparer.OrdinalIgnoreCase));
                bool added = ReportLogo.Apply(report, logo);
                long patchMs = clock.ElapsedMilliseconds - loadMs;

                using (DataSet data = PlaceholderData(report))
                {
                    Program.BindData(report, data);
                    PlaceholderParameters(report);
                    byte[] pdf = Program.ExportPdf(report);
                    long exportMs = clock.ElapsedMilliseconds - loadMs - patchMs;
                    File.WriteAllBytes(outPath, pdf);
                    Console.WriteLine(JsonSerializer.Serialize(new
                    {
                        success = true, run, output = outPath, bytes = pdf.Length,
                        logo = logo == null ? "none" : (added ? "added" : "FAILED"),
                        loadMs, patchMs, bindExportMs = exportMs,
                    }));
                }
                report.Close();
            }
            return 0;
        }

        /// <summary>One row per Crystal table, every field a placeholder of its type.</summary>
        private static DataSet PlaceholderData(ReportDocument report)
        {
            var data = new DataSet();
            foreach (CrystalTable table in report.Database.Tables)
            {
                var dt = new DataTable(table.Name);
                var row = new List<object>();
                foreach (CrystalField field in table.Fields)
                {
                    KeyValuePair<Type, object> sample = Sample(field.ValueType, field.Name);
                    dt.Columns.Add(field.Name, sample.Key);
                    row.Add(sample.Value);
                }
                dt.Rows.Add(row.ToArray());
                data.Tables.Add(dt);
            }
            return data;
        }

        private static KeyValuePair<Type, object> Sample(FieldValueType type, string name)
        {
            switch (type)
            {
                case FieldValueType.NumberField:
                case FieldValueType.CurrencyField:
                    return new KeyValuePair<Type, object>(typeof(decimal), 1m);
                case FieldValueType.Int8sField: case FieldValueType.Int8uField:
                case FieldValueType.Int16sField: case FieldValueType.Int16uField:
                case FieldValueType.Int32sField: case FieldValueType.Int32uField:
                    return new KeyValuePair<Type, object>(typeof(int), 1);
                case FieldValueType.BooleanField:
                    return new KeyValuePair<Type, object>(typeof(bool), false);
                case FieldValueType.DateField:
                case FieldValueType.DateTimeField:
                case FieldValueType.TimeField:
                    return new KeyValuePair<Type, object>(typeof(DateTime), DateTime.Today);
                default:
                    return new KeyValuePair<Type, object>(typeof(string), name);
            }
        }

        private static void PlaceholderParameters(ReportDocument report)
        {
            foreach (ParameterFieldDefinition field in report.DataDefinition.ParameterFields)
            {
                if (field.IsLinked())
                {
                    continue;
                }
                object value;
                switch (field.ParameterValueKind)
                {
                    case ParameterValueKind.NumberParameter: value = 2.0; break;
                    case ParameterValueKind.CurrencyParameter: value = 0m; break;
                    case ParameterValueKind.BooleanParameter: value = false; break;
                    case ParameterValueKind.DateParameter:
                    case ParameterValueKind.DateTimeParameter:
                    case ParameterValueKind.TimeParameter: value = DateTime.Today; break;
                    default: value = field.Name.TrimStart('?'); break;
                }
                var current = new ParameterValues();
                current.Add(new ParameterDiscreteValue { Value = value });
                field.ApplyCurrentValues(current);
            }
        }
    }
}
