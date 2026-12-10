# gnome-speaks — outside backends

Tiered backlog of every outside source or service this project talks to (rule: every project with outside sources keeps this file).
Status: live · planned · idea. Account/plan: what it needs. Caveats: rights/terms. Token: the credential the call needs (name the vault item or the kind, never a value). Token-less by: a route that needs no credential, or "unclear".

| tier | backend | what for | account / plan | caveats | status | Token | Token-less by |
|---|---|---|---|---|---|---|---|
| real API | Azure Speech Services, STT and TTS (`{region}.tts.speech.microsoft.com`) | speech-to-text and text-to-speech; the default speech backend | Azure Speech resource; plan and region unclear in repo | the default `speech_backend` is `azure`, with a local fallback (CLAUDE.md:166) | live | AZURE_SPEECH_KEY (gnome-speaks-service.py:7807); Azure keys also sit in ~/.config/speech-to-cli/config.json (CLAUDE.md:44) | unclear |
| real API | Wyoming LAN server (Piper TTS, Parakeet STT) on the home LAN | primary speech backend when healthy; Azure is the fallback (CLAUDE.md:166) | own LAN host; address not in this repo | failover timing is set in CLAUDE.md:166 | live | none named in repo | unclear |
| real API | LLM providers reached through speech-to-cli and cloud-chat-assistant: Anthropic, OpenAI, Azure AI, Google, DigitalOcean, Puter, and a local OpenAI-compatible server | optional AI conversation and streamed sentence-level TTS (CLAUDE.md:41, CLAUDE.md:152) | per-provider accounts; not named in repo | the Azure GPT content filter blocks a `[SYSTEM:]` prefix (CLAUDE.md:356) | live (optional) | per-provider keys in ~/.config/cloud-chat-assistant/config.json (CLAUDE.md:45); names not in repo | the local OpenAI-compatible server (CLAUDE.md:152), if it needs no key: unclear |

## Where this came from

- Azure Speech as the product's back end: CLAUDE.md:4.
- Azure Speech endpoint and key name: gnome-speaks-service.py:7807, gnome-speaks-service.py:7838; spiel_provider.py:69 (`cognitiveservices/v1` route).
- Azure keys in the speech-to-cli config: CLAUDE.md:44.
- Wyoming LAN fallback and the default backend: CLAUDE.md:166.
- LLM providers and the local OpenAI-compatible server: CLAUDE.md:152; cloud-chat-assistant backend: CLAUDE.md:41, config path CLAUDE.md:45.
- Azure content filter caveat: CLAUDE.md:356.

Skeleton written 2026-12-10 from the repo's own files only; unclear cells are for the owner.
