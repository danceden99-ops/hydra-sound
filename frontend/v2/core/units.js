// Length unit for what people type and read (the DBA wizard's room dimensions).
// The server stores metres; Maintain -> System picks feet (the default) or meters for display.

import { state } from "./store.js";

export const M_TO_FT = 3.28084;

const round = (v, digits) => Math.round(v * 10 ** digits) / 10 ** digits;

/** "ft" or "m", from the saved setting (feet unless meters was chosen). */
export const lengthUnit = () => (state.config?.system?.length_unit === "m" ? "m" : "ft");

/** Metres -> the chosen unit, unrounded. */
export const fromMetres = (m) => (lengthUnit() === "ft" ? m * M_TO_FT : m);

/** The chosen unit -> metres, rounded to 0.1 mm so 16.4042 ft gives exactly 5 m. */
export const toMetres = (v) => round(lengthUnit() === "ft" ? v / M_TO_FT : v, 4);

/** Metres as the number shown in an input box (two decimals in either unit). */
export const inputValue = (m) => round(fromMetres(m), 2);

/** Metres as text with the unit, e.g. "26.0 ft" or "7.92 m". */
export const formatLength = (m) => `${round(fromMetres(m), lengthUnit() === "ft" ? 1 : 2)} ${lengthUnit()}`;
