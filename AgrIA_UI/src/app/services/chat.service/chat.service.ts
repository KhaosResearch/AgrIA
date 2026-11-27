import { HttpClient } from '@angular/common/http';
import { Injectable } from '@angular/core';
import { map, Observable } from 'rxjs';
import { environment } from '../../../environments/environment';
import { IChatParcelResponse } from '../../models/chat.model';

@Injectable({
  providedIn: 'root',
})
export class ChatService {
  private apiUrl = environment.apiUrl;

  constructor(private http: HttpClient) {}

  public loadParcelDataToChat(request: FormData, threadId: string): Observable<IChatParcelResponse> {
    request.append('thread_id', threadId);
    return this.http
      .post<{ response: IChatParcelResponse }>(`${this.apiUrl}/load-parcel-data-to-chat`, request)
      .pipe(map(res => res.response));
  }

  public loadInputSuggestion(request: FormData, threadId: string): Observable<string> {
    request.append('thread_id', threadId);
    return this.http.post<{ response: string }>(`${this.apiUrl}/get-input-suggestion`, request).pipe(map(res => res.response));
  }

  /**
   * Injects the farmer's chat-form parcel data into the thread's state.
   * Used when the farmer fills in the chat parcel form without having loaded a
   * parcel from the parcel finder.
   */
  public sendFormLandUses(request: FormData): Observable<{ injected: boolean }> {
    return this.http
      .post<{ response: { injected: boolean } }>(`${this.apiUrl}/send-form-land-uses`, request)
      .pipe(map(res => res.response));
  }
}
