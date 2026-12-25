| drawing | item | truth | naive | naive err % | reasonable ezdxf | err % | ours | ours err % | ours status |
|---|---|---|---|---|---|---|---|---|---|
| A | fence length (m) | 52 | 84.0 | 61.54 | 84.0 | 61.54 | 52.0 | 0.0 | warning |
| A | curb length (m) | 18.8496 | 12.0 | -36.34 | 18.8517 | 0.01 | 18.849556 | -0.0 | warning |
| A | paving area (m^2) | 60 | 68.0 | 13.33 | None | None | 60.0 | 0.0 | warning |
| A | tree count | 4 | 4 | 0.0 | None | None | 4 | 0.0 | warning |
| B | pipe length (m, drawn in mm) | 8.0 | 13000.0 | 162400.0 | 13000.0 | 162400.0 | 8.0 | 0.0 | before unit confirmed: needs_confirmation; after: ok |
| B | valve count (nested blocks) | 6 | 0 | -100.0 | None | None | 6 | 0.0 | ok |
| C | edge summed plan length incl. 4 m overlap (m) | 23.0 | 24.4031 | 6.1 | 24.4031 | 6.1 | 23.0 | 0.0 | needs_confirmation (NON_ZERO_Z); warnings: PARTIAL_OVERLAP |

| trap | status | stopped instead of ok |
|---|---|---|
| B: unitless drawing measured without confirmed unit | needs_confirmation  | True |
| C: non-zero Z without z_mode | needs_confirmation  | True |
| A: duplicates kept without acceptance | needs_confirmation  | True |
| DWG with no converter installed | error DWG_CONVERTER_NOT_FOUND | True |

Notes:
- Synthetic drawings only. Reproduce with `python docs/benchmark/run_benchmark.py`.
- Vision-LLM reading was not benchmarked.
- Drawing A is `warning` because the PAVE item contains both a closed polyline (40 m^2) and a separate hatch (20 m^2). The sum 60 is correct here, but the tool flags AREA_HATCH_AND_BOUNDARY because a hatch that fills its boundary polyline would be counted twice.
- Drawing C: our value 23 is the summed plan length including a 4 m partial overlap (union length would be 19). Partial overlaps are not merged; the tool warns PARTIAL_OVERLAP and asks about the non-zero Z line instead of returning ok.
- `reasonable ezdxf` leaves area and nested block count empty because that baseline script only sums lengths.
- naive B pipe length is in raw millimetres and counts the duplicated segment, hence the huge error.
