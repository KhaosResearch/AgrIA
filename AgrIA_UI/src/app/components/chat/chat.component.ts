import { Component, inject, signal, ViewChild, WritableSignal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { LangChangeEvent, TranslateModule, TranslateService } from '@ngx-translate/core';
import { ChatAssistantComponent } from './chat-assistant/chat-assistant.component';
import { ParcelFormComponent } from '../parcel-form/parcel-form.component';
import { Router } from '@angular/router';
import { ParcelFinderService } from '../../services/parcel-finder.service/parcel-finder.service';
import { ChatService } from '../../services/chat.service/chat.service';
import { IChatParcelResponse } from '../../models/chat.model';
import { Subscription, take } from 'rxjs';
import { IFindParcelResponse } from '../../models/parcel-finder.model';
import { ParcelFormData, ParcelFormLandUse } from '../../models/parcel-form.model';
import { NotificationService } from '../../services/notification.service/notification.service';

@Component({
  selector: 'app-chat',
  imports: [FormsModule, ChatAssistantComponent, ParcelFormComponent, TranslateModule],
  templateUrl: './chat.component.html',
  styleUrls: ['./chat.component.css'],
})
export class ChatComponent {
  // Image file
  public imageFile: File | null = null;
  // Image URL/path for the preview module
  public imagePreviewUrl: string | null = null;
  // Pending Uploaded Image file (waiting to be sent)
  public uploadImageFile: File | null = null;
  // Pending Image URL/path (waiting to be sent)
  public uploadImagePreviewUrl: string | null = null;
  // Parcel's image information
  public parcelImageInfo: string = '...';
  // User's chat input
  public userInput: string = '';
  // Parcel form data (land use, irrigation, slope) shown in the chat. The
  // `land_uses` array is the pre-filled input bound to the form; the farmer's
  // edits are tracked separately in `parcelFormValues` (the source of truth sent
  // to the backend for the eco-regime + CAP application assist).
  protected parcelData: { land_uses: ParcelFormLandUse[]; cap_assist: boolean } | null = null;
  protected parcelFormValues: ParcelFormLandUse[] = [];
  // Loading variable for styling
  public isLoading: WritableSignal<boolean> = signal(false);

  @ViewChild(ChatAssistantComponent) chatAssistant!: ChatAssistantComponent;

  // Service to communicate parcel info from parcel finder to chat
  private parcelFinderService = inject(ParcelFinderService);
  // Service for notifications
  private notificationService = inject(NotificationService);
  // Chat service
  private chatService = inject(ChatService);
  // Translation service
  private translateService = inject(TranslateService);
  // Router for navigation
  private router: Router = inject(Router);
  // Subscription handler
  private subscription = new Subscription();

  ngOnInit() {
    // Subscribe to language changes
    this.subscription.add(
      this.translateService.onLangChange.subscribe((event: LangChangeEvent) => {
        console.log('Language changed to:', event.lang);
        this.loadParcelDescription();
      })
    );

    this.parcelFinderService.parcelInfo$.pipe(take(1)).subscribe(parcel => {
      if (parcel) {
        if (!parcel.hasBeenDescribed) {
          this.notificationService.showNotification('chat.load-parcel-finder-data-info', '', 'info');
        }
        // Delay template updates to avoid ExpressionChangedAfterItHasBeenCheckedError
        setTimeout(() => {
          this.imagePreviewUrl = parcel.imagePath;
          this.loadParcelDescription();
          // Pre-fill the chat parcel form from the SIGPAC data and remember the
          // farmer's "Eco-regime + PAC application assist" opt-in.
          this.parcelData = {
            land_uses: this.buildParcelFormData(parcel),
            cap_assist: parcel.capAssist ?? false,
          };
          this.parcelFormValues = this.parcelData.land_uses;
          if (!parcel.hasBeenDescribed) {
            this.sendParcelInfoToChat(parcel);
          }
        }, 500);
      }
    });
  }

  private loadParcelDescription() {
    const formData = new FormData();
    formData.append('lang', `${this.translateService.currentLang}`);

    this.parcelFinderService
      .loadParcelDescription(formData)
      .pipe(take(1))
      .subscribe({
        next: (response: string) => {
          this.parcelImageInfo = response;
        },
        error: err => {
          let errorKey = 'chat.load-parcel-finder-data-error';
          let errorMsg = err.error.error;
          if (err.error.error?.includes('The model is overloaded')) {
            errorKey = 'chat.model-overloaded-error';
            errorMsg = '';
          }
          this.notificationService.showNotification(errorKey, errorMsg, 'error', 10000);
        },
      });
  }

  /**
   * Builds the chat parcel-form rows from the SIGPAC data sent by the parcel
   * finder: one row per land use, with surface from `usos` and the irrigation /
   * slope coefficients from the matching `query` entry (matched by SIGPAC code).
   *
   * @param parcel - The selected parcel response.
   */
  private buildParcelFormData(parcel: IFindParcelResponse): ParcelFormLandUse[] {
    const usos = parcel.metadata?.usos ?? [];
    const query = parcel.metadata?.query ?? [];
    return usos.map(uso => {
      const code = (uso.uso_sigpac || '').split('-')[0].trim();
      const qMatch =
        query.find(q => (q.uso_sigpac || '').split('-')[0].trim() === code) ||
        query.find(q => q.uso_sigpac === uso.uso_sigpac);
      return {
        uso_sigpac: uso.uso_sigpac,
        superficie_admisible: uso.superficie_admisible ?? null,
        coef_regadio: qMatch?.coef_regadio ?? null,
        pendiente_media: qMatch?.pendiente_media ?? null,
      };
    });
  }

  /**
   * Handles edits in the chat parcel form. Keeps the current values as the
   * source of truth sent to the backend for the eco-regime + CAP assist.
   *
   * @param data - The current form values.
   */
  public onParcelFormChange(data: ParcelFormData): void {
    this.parcelFormValues = data.land_uses;
  }

  /**
   * Takes detected parcel info and sends it to chat assistant for image description.
   *
   * @param parcel
   */
  private sendParcelInfoToChat(parcel: IFindParcelResponse) {
    this.chatAssistant.showMessageIcon();
    const [__, year, month] = this.imagePreviewUrl?.split('/')?.pop()?.split('.')[0].split('_') || [];

    const formData = new FormData();
    formData.append('imageDate', `${month}/${year}`);
    formData.append('landUses', JSON.stringify(parcel.metadata.usos));
    formData.append('query', JSON.stringify(parcel.metadata.query));
    formData.append('imageFilename', parcel.imagePath?.split('/')?.pop() ?? '');
    // Combined "Eco-regime + PAC application assist" opt-in + the farmer's
    // confirmed land-use / irrigation / slope values from the chat form.
    formData.append('capAssist', String(this.parcelData?.cap_assist ?? false));
    formData.append('formLandUses', JSON.stringify(this.parcelFormValues));
    formData.append('lang', String(this.translateService.currentLang));

    this.chatService
      .loadParcelDataToChat(formData, this.chatAssistant.threadId)
      .pipe(take(1))
      .subscribe({
        next: (response: IChatParcelResponse) => {
          this.notificationService.showNotification('chat.load-parcel-finder-data-success', '', 'success');
          this.loadParcelDescription();
          parcel.parcelInfo = response.imageDesc;
          this.chatAssistant.hideMessageIcon();
          this.chatAssistant.displayResponse(response.text);
        },
        error: err => {
          this.notificationService.showNotification('chat.load-parcel-finder-data-error', err.error.error, 'error', 10000);
          this.chatAssistant.hideMessageIcon();
        },
      });
    // Update the parcel info in the service
    parcel.hasBeenDescribed = true;
    this.parcelFinderService.setParcelInfo(parcel);
  }

  get displayImageName(): string | undefined {
    const fileName = this.imagePreviewUrl?.split('/').pop();
    return (fileName?.length ?? 0) < 2 ? this.imageFile?.name : fileName;
  }

  /**
   * Reads image file and stores it pending send user input.
   *
   * @param event
   */
  public onFileSelected(event: any): void {
    const files = event.target.files;
    if (files.length > 0) {
      const uploadedFile = files[0] as File
      this.uploadImageFile = uploadedFile;

      // Create a preview URL
        const reader = new FileReader();
      if (uploadedFile.type.includes("image")) {
        reader.onload = (e: any) => {
          this.uploadImagePreviewUrl = e.target.result;
        };
      }
      reader.readAsDataURL(this.uploadImageFile as Blob);
    } 
    else {
      this.uploadImageFile = null;
      this.uploadImagePreviewUrl = null;
    }
  }

  /**
   * Removes uploaded file
   */
  public removeUploadedFile() {
    this.uploadImageFile = null;
    this.uploadImagePreviewUrl = null;

  }
  /**
   * Check if the Chat Assistatn is still loading its reply
   * @returns boolean
   */
  private isAssistantLoading(): boolean {
    const history = this.chatAssistant?.chatHistory;

    // Safely check if history exists, has entries, and the last one has 'loading: true'
    if (history && history.length > 0) {
      const lastMessage = history[history.length - 1];

      // Use the optional chaining operator (?) for safety
      // The !! converts the result to a boolean (true/false)
      return !!lastMessage?.loading;
    }
    return false;
  }

  /**
   * Collect and send user input to LLM's chat in backend.
   *
   */
  public sendUserInput(): void {
    if (this.isAssistantLoading()) {
      console.warn('Cannot send message: Assistant is loading a response.');
      return;
    }
    if (this.userInput.trim()) {
      this.chatAssistant.addUserMessage(this.userInput, this.uploadImageFile);
      if(this.uploadImageFile?.type.includes("image")){
        this.imageFile = this.uploadImageFile;
        this.imagePreviewUrl = this.uploadImagePreviewUrl;

        const reader = new FileReader();
        reader.readAsDataURL(this.uploadImageFile as Blob);

        this.parcelImageInfo = "..."
      }
        this.uploadImageFile = null;
        this.uploadImagePreviewUrl = null;

      this.clearUserInput();
    }
  }

  /**
   * Deletes user import from text area.
   *
   */
  public clearUserInput() {
    this.userInput = '';
    this.chatAssistant.scrollToBottom(0);
  }

  /**
   * Provides user input suggestion based on last LLM answer.
   *
   */
  public getInputSuggestion() {
    this.notificationService.showNotification('chat.suggestion-info', '', 'info');
    this.isLoading.set(true);
    document.body.style.cursor = 'progress';
    const formData = new FormData();
    formData.append('lang', `${this.translateService.currentLang}`);
    this.chatService.loadInputSuggestion(formData, this.chatAssistant.threadId).subscribe({
      next: (response: string) => {
        this.notificationService.showNotification('chat.suggestion-success', '', 'success');
        this.userInput = response;
        document.body.style.cursor = 'default';
        this.isLoading.set(false);
      },
      error: err => {
        this.notificationService.showNotification('chat.suggestion-error', `\n${err.error.error}`, 'error', 10000);
        console.error('Parcel fetch failed', err);
        document.body.style.cursor = 'default';
        this.isLoading.set(false);
      },
      complete: () => {
        this.isLoading.set(false);
        document.body.style.cursor = 'default';
      },
    });
  }

  /**
   * Sends a CAP workflow command (status, pause, cancel) to the assistant.
   * Injects a routing tag (###CAP_*###) so the backend fast-path routes
   * deterministically without an LLM classifier call. The tag is sent to
   * the backend; the user sees a human-readable label in the bubble.
   *
   * @param command - One of 'status', 'pause', 'cancel'
   */
  public sendCapCommand(command: string): void {
    if (this.isAssistantLoading()) {
      console.warn('Cannot send CAP command: Assistant is loading a response.');
      return;
    }
    const lang = this.translateService.currentLang;
    const commands: Record<string, { tag: string; display: Record<string, string> }> = {
      status: {
        tag: '###CAP_STATUS###',
        display: {
          es: 'Muéstrame el estado de mi solicitud',
          en: 'Show me the status of my application',
        },
      },
      pause: {
        tag: '###CAP_PAUSE###',
        display: {
          es: 'Pausa mi solicitud',
          en: 'Pause my application',
        },
      },
      cancel: {
        tag: '###CAP_CANCEL###',
        display: {
          es: 'Cancela mi solicitud',
          en: 'Cancel my application',
        },
      },
    };
    const cmd = commands[command];
    if (!cmd) {
      console.warn(`Unknown CAP command: ${command}`);
      return;
    }
    const display = cmd.display[lang] ?? cmd.display['en'];
    // Tag goes to the backend (fast-path routing); display goes to the bubble.
    this.chatAssistant.addUserMessage(cmd.tag, null, display);
  }

  /**
   * Reroute to parcel finder form view
   *
   */
  public goToParcelFinderView(): void {
    this.router.navigate(['/parcel-finder']);
  }
}
