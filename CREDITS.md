# Oracle protocol research

Thanks to [b0dea](https://github.com/b0dea/sagecoffee/tree/22b53d3) for documenting the Oracle Dual Boiler's remote wake behaviour, firmware metadata, display units, auto-off values and schedule replacement protocol, and to the [contributors to that work](https://github.com/b0dea/sagecoffee/blob/22b53d3/CREDITS.md). This release integrates those observations with Simon Green's existing connection and schedule handling. See [the protocol notes](https://github.com/b0dea/sagecoffee/blob/22b53d3/docs/api.md).

| Code | Human-readable description | Basis |
| --- | --- | --- |
| 29120 | Tank empty or missing | Observed on an Oracle Dual Boiler |
| 31102 | Low water | Existing SageHA mapping and reported vendor fault table |

Other numeric codes remain available without inferred labels.
