/**
 * A single editable land-use row in the chat parcel form.
 *
 * These values are pre-filled from the SIGPAC data sent by the parcel finder
 * and can be corrected by the farmer. They are the source of truth for the
 * combined eco-regime + CAP application assist, so they override the raw
 * SIGPAC values on the backend.
 */
export interface ParcelFormLandUse {
  /** SIGPAC land-use code, e.g. "OV", "VI", "TA", "TA-OLIVO". */
  uso_sigpac: string;
  /** Eligible surface in hectares. */
  superficie_admisible: number | null;
  /** Irrigation coefficient, 0-100 (%). */
  coef_regadio: number | null;
  /** Mean slope coefficient, 0-100 (%). Relevant for woody crops. */
  pendiente_media: number | null;
}

/** The full parcel form payload sent to the backend. */
export interface ParcelFormData {
  land_uses: ParcelFormLandUse[];
}

/**
 * SIGPAC land-use codes for which the slope coefficient is meaningful (woody
 * crops). The backend only applies slope to these, so the form highlights the
 * slope column for them. Shared here so both the parcel drawer and the chat
 * parcel form reference the same list.
 */
export const WOODY_CROPS_LIST = ['OV', 'VI', 'TA', 'OL', 'FR', 'VO'];
