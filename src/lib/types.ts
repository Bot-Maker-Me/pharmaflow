/**
 * Domain model for PharmFlow AI.
 *
 * The shapes below mirror the JSON contract returned by the Vision AI
 * extraction endpoint (see `src/services/vision.ts`) so that the same objects
 * can be rendered, edited, verified and pushed to the desktop helper.
 */

export type PmsId = "kroll" | "propelrx" | "winrx";

export type ScriptStatus = "pending" | "verified" | "pushed";

export type DinStatus = "verified" | "unverified" | "invalid" | "compound";

export type ConfidenceLevel = "high" | "medium" | "low";

/** Normalised (0–1) bounding box relative to a rendered document page. */
export interface BBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface DinCandidate {
  din: string;
  brand: string;
  company: string;
  strength: string;
  form: string;
  /** How often this pharmacy dispensed it (Kroll SQL candidates only). */
  uses?: number;
}

export interface Medication {
  id: string;
  drug_name: string;
  din: string;
  strength: string;
  quantity: number;
  refills: number;
  sig: string;
  is_compound: boolean;
  confidence: number;
  din_status: DinStatus;
  /** Generic name from Health Canada's DPD (brand "Lasix" -> "furosemide"): what Kroll's history / drug search types. */
  generic_name?: string;
  /** DINs the pharmacy can choose from when the fax had none (Kroll drug table / Health Canada DPD). */
  din_candidates?: DinCandidate[];
  /** Where an auto-filled DIN came from: fax, kroll_drug_record, kroll_sql, dpd_unique_match, staff_selected. */
  din_source?: string;
  /** Brand / ingredient resolved from the Health Canada DPD cross-reference. */
  din_product?: string;
  bbox?: BBox;
  field_scores: Record<string, number>;
}

export interface Patient {
  full_name: string;
  dob: string;
  health_card_num: string;
  confidence: number;
  bbox?: BBox;
  field_scores: Record<string, number>;
}

export interface Prescriber {
  name: string;
  license_number: string;
  confidence: number;
  bbox?: BBox;
  field_scores: Record<string, number>;
}

/** Frozen copy of values when the script first entered the queue (for learning). */
export interface ExtractionSnapshot {
  patient: { full_name: string; dob: string; health_card_num: string };
  prescriber: { name: string; license_number: string };
  medications: Array<{
    drug_name: string;
    din: string;
    strength: string;
    quantity: number;
    refills: number;
    sig: string;
  }>;
}

export interface Script {
  id: string;
  documentId: string;
  documentName: string;
  pageNumber: number;
  /** 0-based index of the script within its page. */
  indexOnPage: number;
  totalOnPage: number;
  patient: Patient;
  prescriber: Prescriber;
  medications: Medication[];
  overallConfidence: number;
  illegible: boolean;
  flags: string[];
  notes: string;
  status: ScriptStatus;
  dinVerifiedCount: number;
  verifiedAt?: string;
  pushedAt?: string;
  pushedTo?: PmsId;
  /** Set when this script came from a fax the agent read in Kroll's Inbound Docs (dbo.Mail id). */
  faxMailId?: number;
  faxStoreId?: string;
  /** Fax time (Kroll server clock) and sender, used to find the fax in Kroll's Inbound Docs list. */
  faxReceived?: string;
  faxFrom?: string;
  /** Original AI / intake values; used to learn when the tech corrects fields. */
  extractionSnapshot?: ExtractionSnapshot;
}

export interface DocumentPage {
  pageNumber: number;
  is_prescription: boolean;
  is_cover_page: boolean;
  /** Rendered page image (uploaded images and generated sample faxes). */
  imageUrl?: string;
}

export interface ProcessedDocument {
  id: string;
  name: string;
  kind: "pdf" | "image";
  sizeBytes: number;
  pageCount: number;
  addedAt: string;
  /** Raw bytes used for PDF rendering via pdf.js. */
  pdfData?: ArrayBuffer;
  pages: DocumentPage[];
}

export interface PipelineState {
  active: boolean;
  stage: string;
  progress: number;
}

export interface Settings {
  pms: PmsId;
  /** Base URL of the local desktop helper, e.g. http://localhost:48120 */
  helperUrl: string;
  /** Shared secret for the local helper (config.ini [Helper] TOKEN). Empty = none. */
  helperToken: string;
  /** Base URL of the PharmFlow API. Empty = same origin (recommended on Vercel). */
  apiBaseUrl: string;
  /** Access token for POST /api/extract (Vercel env EXTRACT_ACCESS_TOKEN). */
  apiToken: string;
  extractionMode: "demo" | "live";
  autoAdvance: boolean;
  highThreshold: number;
  mediumThreshold: number;
  theme: "light" | "dark";
}

export const DEFAULT_SETTINGS: Settings = {
  pms: "kroll",
  helperUrl: "http://localhost:48120",
  helperToken: "",
  apiBaseUrl: "",
  apiToken: "",
  extractionMode: "live",
  autoAdvance: true,
  highThreshold: 0.9,
  mediumThreshold: 0.7,
  theme: "light",
};
