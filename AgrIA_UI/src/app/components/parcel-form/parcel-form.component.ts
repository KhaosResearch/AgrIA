import { Component, EventEmitter, Input, OnChanges, Output, SimpleChanges } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { TranslateModule } from '@ngx-translate/core';
import { ParcelFormData, ParcelFormLandUse } from '../../models/parcel-form.model';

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
  imports: [TranslateModule, FormsModule],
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

  ngOnChanges(changes: SimpleChanges): void {
    // Only react to the input rows; copy them so edits do not mutate the source.
    if (changes['landUses']) {
      this.land_uses = (this.landUses ?? []).map(u => ({ ...u }));
    }
  }

  /** Notify the host of the current form values. */
  protected onFieldChange(): void {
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
