"""Shared piece-wise linear AQI sub-index interpolation helper."""

from typing import Optional, Sequence, Tuple


def interpolate_aqi_sub_index(
    concentration: Optional[float],
    breakpoints: Sequence[Tuple[float, float]],
    aqi_bands: Sequence[Tuple[int, int, str]],
) -> Optional[int]:
    """Evaluate piece-wise linear sub-index across continuous breakpoint bands.

    First interval is inclusive `[B_LO, B_HI]`; subsequent intervals are `(B_LO, B_HI]`.
    Concentrations exceeding the top band are capped at `500`.
    """
    if concentration is None or concentration < 0:
        return None

    for idx, (b_lo, b_hi) in enumerate(breakpoints):
        is_in_range = (b_lo <= concentration <= b_hi) if idx == 0 else (b_lo < concentration <= b_hi)
        is_above_max = idx == len(breakpoints) - 1 and concentration > b_hi

        if is_in_range or is_above_max:
            if is_above_max:
                return 500
            i_lo, i_hi, _ = aqi_bands[idx]
            sub_index = ((i_hi - i_lo) / (b_hi - b_lo)) * (concentration - b_lo) + i_lo
            return int(round(sub_index))

    return None
