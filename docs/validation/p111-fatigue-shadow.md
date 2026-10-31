# P1-11 fatigue shadow validation

Model: p1-11-fatigue-v1. A/B/C remain independent. No user recommendation.

A decay priors: systemic 36h, muscular 48h; C decay prior: 84h. No personal calibration.

| Fixture | New A (AU total) | Legacy A if projected kg/reps | B status |
|---|---:|---:|---|
| reps_rir2 | 10.123941056820026 | 10.123941 | complete |
| reps_rir0 | 13.665891002928817 | 13.665891 | complete |
| seconds_miss | 10.123941056820026 | unsupported | unavailable |
| steps_miss | 10.123941056820026 | unsupported | unavailable |

| Regional fixture | rho=.25 | rho=.5 | rho=.75 |
|---|---:|---:|---:|
| spec_11_7_1 | 1.000000 | 1.000000 | 1.000000 |
| spec_11_7_2 | 1.166667 | 1.166667 | 1.166667 |
| spec_11_7_3 | 1.000000 | 1.000000 | 1.000000 |
| spec_11_7_4 | 1.050000 | 1.100000 | 1.150000 |
| spec_11_7_5 | 1.225000 | 1.283333 | 1.341667 |
| spec_11_7_6 | 0.750000 | 0.500000 | 0.250000 |
| spec_11_7_7 | 1.062500 | 1.125000 | 1.187500 |
| spec_11_7_8 | 0.833333 | 0.833333 | 0.833333 |
| spec_11_7_9 | 1.166667 | 1.166667 | 1.166667 |
| spec_11_7_10 | 1.333333 | 1.333333 | 1.333333 |

Arithmetic discrepancies: 0.

Legacy/new differences: seconds/steps and elastic loads retain AU with explicit unsupported B; unknown quantity remains unknown; empty sled has positive saved-model reference, never invented tare.

Sensitivity: magnitudes vary with rho, especially empty sled. These are model assumptions, not physiological confidence intervals. No C-based recovery or deload conclusion is produced.

Release gate: default remains legacy. Shadow keeps supported legacy decisions, suppresses false recovery certainty for unmeasurable new work. Active A requires same owner/model/context/coverage and sufficient channel history; old chronic values are never AU baselines. Unknown data does not prohibit the whole workout.
