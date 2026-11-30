import { Component, EventEmitter, Input, OnChanges, Output, SimpleChanges, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { LangChangeEvent, TranslateModule, TranslateService } from '@ngx-translate/core';
import { ParcelFormData, ParcelFormLandUse } from '../../models/parcel-form.model';
import { ICropClassification } from '../../models/parcel-drawer.model';
import { ParcelFinderService } from '../../services/parcel-finder.service/parcel-finder.service';
import { NotificationService } from '../../services/notification.service/notification.service';
import { Subscription } from 'rxjs';

/**
 * Reusable parcel land-use / irrigation / slope form.
 *
 * Pre-filled from the SIGPAC data sent by the parcel finder (`landUses` input)
 * and editable by the farmer. Emits the current values on every change so the
 * host (the chat) can send them to the backend for the eco-regime + CAP
 * application assist.
 */
@Component({
  selector: 'app-parcel-form',
  imports: [CommonModule, TranslateModule, FormsModule],
  templateUrl: './parcel-form.component.html',
  styleUrl: './parcel-form.component.css',
})
export class ParcelFormComponent implements OnChanges {
  /** Land-use rows to pre-fill the form with (from the parcel finder). */
  @Input() landUses: ParcelFormLandUse[] = [];
  /** Emits the current form values whenever any field changes or a row is added/removed. */
  @Output() formChange = new EventEmitter<ParcelFormData>();

  /** Local, editable copy of the input rows. */
  protected land_uses: ParcelFormLandUse[] = [];

  /** SIGPAC crop classifications loaded for the land-use dropdown. */
  protected cropClassification: ICropClassification[] = [];
  /** Grouped crop classifications by type and subtype (for the dropdown optgroups). */
  protected groupedCropClassification: Record<string, Record<string, ICropClassification[]>> = {};

  // Service to load SIGPAC crop classifications
  private parcelFinderService = inject(ParcelFinderService);
  // Translation service (for the current language and change events)
  private translateService = inject(TranslateService);
  // Notification service (for showing validation errors)
  private notificationService = inject(NotificationService);
  // Subscription handler
  private subscription = new Subscription();

  ngOnInit(): void {
    this.loadCropClassifications();
    // Reload the classifications when the language changes (the JSON is per-language).
    this.subscription.add(
      this.translateService.onLangChange.subscribe((event: LangChangeEvent) => {
        this.loadCropClassifications();
      })
    );
  }

  ngOnDestroy(): void {
    this.subscription.unsubscribe();
  }

  /**
   * Loads the SIGPAC crop classifications from the service and groups them by
   * type and subtype, mirroring the parcel-drawer pattern.
   */
  private loadCropClassifications(): void {
    this.parcelFinderService.loadCropClassifications(this.translateService.currentLang).subscribe({
      next: (cropClassification: ICropClassification[]) => {
        this.cropClassification = cropClassification;
        this.groupedCropClassification = this.groupByTypeAndSubtype(cropClassification);
      },
      error: err => {
        console.error('Error loading crop classifications:', err);
      },
    });
  }

  /**
   * Groups crop classifications by type and subtype.
   *
   * @param data - Array of crop classifications to be grouped.
   * @returns An object where keys are types and values are objects with subtypes as keys.
   */
  private groupByTypeAndSubtype(data: ICropClassification[]): Record<string, Record<string, ICropClassification[]>> {
    const grouped: Record<string, Record<string, ICropClassification[]>> = {};
    for (const item of data) {
      const type = item.type || 'Unknown';
      const subtype = item.subtype1 || item.subtype2 || '\u2610';
      if (!grouped[type]) grouped[type] = {};
      if (!grouped[type][subtype]) grouped[type][subtype] = [];
      grouped[type][subtype].push(item);
    }
    return grouped;
  }

  /**
   * Resolves the human-readable name for a SIGPAC land-use code.
   *
   * The form stores the code (e.g. "OV", "TA-OLIVO"); this returns the
   * classification's name so the dropdown can show "OV — Olivar".
   *
   * @param code - The SIGPAC land-use code.
   * @returns The classification name, or an empty string if not found.
   */
  protected resolveCropName(code: string): string {
    if (!code) return '';
    const cleaned = code.split('-')[0].trim();
    const item = this.cropClassification.find(c => c.class === cleaned || c.class === code);
    return item ? item.name : '';
  }

  /** Utility to iterate over the grouped object's keys in the template. */
  protected objectKeys = Object.keys;

  ngOnChanges(changes: SimpleChanges): void {
    // Only react to the input rows; copy them so edits do not mutate the source.
    if (changes['landUses']) {
      this.land_uses = (this.landUses ?? []).map(u => ({ ...u }));
    }
  }

  /**
   * Clamp a numeric field value to the valid range [min, max].
   * Returns null for empty / non-numeric input so the backend receives
   * a proper null instead of an empty string.
   */
  private clampNumeric(value: unknown, min: number, max: number): number | null {
    if (value === null || value === undefined || value === '') return null;
    const num = typeof value === 'number' ? value : parseFloat(String(value));
    if (Number.isNaN(num)) return null;
    return Math.min(Math.max(num, min), max);
  }

  /**
   * Check whether a raw value is a valid, finite number within [min, max].
   * Returns false for null/undefined/empty (those are "not filled in" and
   * are allowed), and for any value that cannot be parsed as a number or
   * falls outside the range.
   */
  private isOutOfRange(value: unknown, min: number, max: number): boolean {
    if (value === null || value === undefined || value === '') return false;
    const num = typeof value === 'number' ? value : parseFloat(String(value));
    if (Number.isNaN(num) || !Number.isFinite(num)) return true;
    return num < min || num > max;
  }

  /**
   * Returns true if any row has a numeric field that is not a valid number
   * or falls outside its allowed range. Used by the host as a final guard
   * before sending data to the backend.
   */
  public hasInvalidValues(): boolean {
    return this.land_uses.some(row =>
      this.isOutOfRange(row.superficie_admisible, 0, Infinity) ||
      this.isOutOfRange(row.coef_regadio, 0, 100) ||
      this.isOutOfRange(row.pendiente_media, 0, 100)
    );
  }

  /**
   * Returns true if the raw value is non-empty but not a valid, finite
   * number (e.g. the user typed "--54546" and the browser kept the string).
   * Null / undefined / empty string are "not filled in" and are NOT invalid.
   */
  private isUnparseable(value: unknown): boolean {
    if (value === null || value === undefined || value === '') return false;
    const num = typeof value === 'number' ? value : parseFloat(String(value));
    return Number.isNaN(num) || !Number.isFinite(num);
  }

  /**
   * Sanitise all numeric fields in the form rows: clamp to valid ranges and
   * convert empty strings to null. Mutates the rows in place.
   *
   * Before clamping, checks whether any field holds a raw value that is not
   * a valid number (e.g. "--54546"). If so, the field is reset to null and
   * a notification is shown so the farmer knows to re-enter the value.
   */
  private sanitizeRows(): void {
    let hadUnparseable = false;
    for (const row of this.land_uses) {
      if (this.isUnparseable(row.superficie_admisible) ||
          this.isUnparseable(row.coef_regadio) ||
          this.isUnparseable(row.pendiente_media)) {
        hadUnparseable = true;
      }
      row.superficie_admisible = this.clampNumeric(row.superficie_admisible, 0, Infinity);
      row.coef_regadio = this.clampNumeric(row.coef_regadio, 0, 100);
      row.pendiente_media = this.clampNumeric(row.pendiente_media, 0, 100);
    }
    if (hadUnparseable) {
      this.notificationService.showNotification('parcelForm.invalidNumeric', '', 'error', 6000);
    }
  }

  /** Notify the host of the current form values (after clamping). */
  protected onFieldChange(): void {
    this.sanitizeRows();
    this.formChange.emit({ land_uses: this.land_uses });
  }

  /** Append an empty row so the farmer can declare an extra land use. */
  protected addLandUse(): void {
    this.land_uses.push({
      uso_sigpac: '',
      superficie_admisible: null,
      coef_regadio: null,
      pendiente_media: null,
    });
    this.onFieldChange();
  }

  /** Remove a row by index. */
  protected removeLandUse(index: number): void {
    this.land_uses.splice(index, 1);
    this.onFieldChange();
  }
}
