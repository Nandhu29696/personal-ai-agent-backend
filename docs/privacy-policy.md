# Personal AI Agent privacy policy (draft)

> **Draft for review.** This describes what the Personal AI Agent code in this repository actually does. Have it reviewed by someone qualified before you publish it. Replace the placeholders in square brackets.

Last updated: [date]

Personal AI Agent is a personal assistant app run by [operator name and address] ("we"). This policy explains what Personal AI Agent stores, why, who it is shared with, and how you can see or delete it.

## What we store

| Data | Why | How long |
|---|---|---|
| Your email address, name and, if you sign in with Google, your Google profile picture | To create your account and sign you in | Until you delete your account |
| Your password, stored only as an Argon2id hash | To sign you in with email and password | Until you change it or delete your account |
| Sign-in sessions (device name, times) | To keep you signed in and let you sign out other devices | Until they expire or you sign out |
| Tasks, reminders and the actions you approve or reject | The Task Agent and the approval step | Until you delete them or your account |
| Saved places (for example "Home") | Weather forecasts and warnings, trip budgets | Until you remove them |
| Trips you plan: destination, dates, travellers, interests, notes | The Travel Agent | Until you delete the trip or your account |
| News topics, keywords and muted words | Picking your news | Until you change them |
| Alert settings, push notification token of your phone, and, if you turn on WhatsApp, your phone number | Sending you alerts on the channels you choose | Until you turn the channel off or delete your account |
| If you connect Gmail or Outlook: nothing from your mail is saved in our database. Recent message headers (sender, subject, date, labels) and a short snippet are fetched live when you open Email and held only in the server's memory for a few minutes; message bodies are read to summarise a thread and are not kept. Summaries are also memory only (reused for up to an hour). We keep only the time of the last check and any error | Sorting and summarising your email | Minutes in memory; cleared on restart or when you disconnect that mailbox |
| Your chat with the assistant (your messages, its answers and the actions it took) | Showing your conversation and letting the assistant remember context | Until you delete the conversation or your account |
| Health entries you add (medicines, appointments, logs, medical profile). Free text is encrypted with AES-256-GCM | The Health Agent and its reminders | Until you delete them or your account |
| Documents you upload (reports, bookings, papers, scans and photos): the file, its title and name, and its extracted text are encrypted with AES-256-GCM. Text in scans and photos is read by a program on our own server; the picture is not sent to any outside service. When you ask the assistant a question, short passages from your documents are sent to the AI model only if you have allowed that kind of document (health papers are off by default; you can change this at any time in Documents) | Keeping your papers in one place and letting the assistant answer from them | Until you delete the document or your account |
| Announcements you have seen (kept on your device) | Not showing the same notice twice | Until you sign out or clear the app's storage |
| If you connect Google Calendar, Gmail or Outlook: access tokens, encrypted with AES-256-GCM | Reading your calendar and email on your behalf | Until you disconnect, which deletes them (and revokes access at Google) |
| A log of security-relevant events (for example "password changed") | Protecting your account | Until you delete your account |

Personal AI Agent never stores your emails (neither bodies nor message lists), never sends email, never books travel and never makes payments.

## Who we share data with

We do not sell your data or use it for advertising. We share only what each service needs to do its job:

- **Google**: sign-in, and Calendar and Gmail if you connect them.
- **Microsoft**: Outlook mail, if you connect it (Microsoft Graph).
- **Open-Meteo and Nominatim (OpenStreetMap)**: the coordinates of your saved places and trips, to get forecasts and place names. If you allow your device location on the Weather page, those coordinates are used the same way.
- **Expo and Google Firebase / Apple Push Notification service**: your push token and the text of each alert, to deliver push notifications.
- **Meta (WhatsApp Cloud API)**, only if you turn on WhatsApp: your phone number and alert text.
- **Our email provider** [name]: your email address and alert or export emails.
- **Your phone's or browser's speech service** (for example Google on Android, Apple on iOS), only while you talk to the assistant: your voice, to turn it into text. We receive and keep the text, as part of your chat, and never the audio.
- **Our AI model provider, Google (Gemini)**, only while we have it enabled: the text needed for a task, such as your chat messages, email subjects and snippets or your trip details. We use it only to produce your summaries and plans. [State whether the provider keeps or trains on this data.]
- **Our hosting provider** [name], where the database runs.

News stories come from public RSS feeds. Fetching them shares nothing about you. News isn't stored: it is fetched when you read it and kept in memory for a few minutes.

## Your choices and rights

In the app, under **Settings → Account**:

- **Email me a copy of my data**: sends a JSON file of everything listed above, minus secrets such as password hashes and tokens.
- **Change password** and **Sign out of all devices**.
- **Delete account**: permanently deletes your account and all of the data above straight away, and revokes Personal AI Agent's access to your Google account. Stored Microsoft access is deleted; you can also remove the app in your Microsoft account.

You can disconnect Google Calendar, Gmail or Outlook in Settings at any time, and turn off any alert channel under Alerts.

[Add the rights that apply where you operate, for example under UK GDPR or GDPR: access, correction, deletion, restriction, objection and portability, and the right to complain to a supervisory authority. Add a contact for privacy requests.]

## Security

Passwords are hashed with Argon2id. Google and Microsoft tokens are encrypted. Connections to our servers use HTTPS. Sign-in attempts are rate-limited and accounts lock after repeated failures.

## Google user data

Personal AI Agent's use of information received from Google APIs follows the [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), including the Limited Use requirements.

## Children

Personal AI Agent is not intended for children under [13 / 16].

## Changes

We will update this page and the date above when this policy changes, and tell you in the app about significant changes.

## Contact

[privacy contact email]
