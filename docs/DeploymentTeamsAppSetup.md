# Deploy the app to Teams and Microsoft 365 Copilot

The same app package makes the agent available in Teams personal chats and [Microsoft 365 Copilot](https://learn.microsoft.com/en-us/microsoftteams/platform/m365-apps/enable-agent-app-copilot).

## Prerequisites

Before proceeding with the deployment, ensure that you have completed the steps outlined in the following documents:
- [Deployment Prerequisites](/docs/DeploymentPrerequisites.md)
- [Deployment of the Baseline infrastructure](/docs/DeploymentBaseline.md)
- [Deployment of Reference Implementation](/docs/DeploymentReferenceImplementation.md)

## File download identity

Use **Teams personal chats** for document uploads. The Microsoft 365 Agents SDK handles the activity; the app [downloads the file directly](https://learn.microsoft.com/en-us/microsoftteams/platform/bots/how-to/bots-filesv4#update-an-existing-bot-to-authenticate-file-requests). It does not upload files to Teams.

Terraform assigns the same user-assigned managed identity to Azure Bot and App Service. Verify that `AUTH_TYPE=UserManagedIdentity`, `CLIENT_ID` is the Azure Bot Microsoft App ID (`bots[0].botId`), and `TENANT_ID` is the identity's home tenant. The reference deployment also sets `MANAGED_IDENTITY_CLIENT_ID` to that identity for other Azure services. The file token uses **`CLIENT_ID`**, not the SSO registration, a user token, Microsoft Graph or the Bot Framework scope.

For each file the app uses `content.tenantId`, falling back to `channelData.tenant.id` only when absent. Managed identity cannot request a token outside its home tenant. Missing or foreign tenants are rejected. The app accepts HTTPS links on commercial `<tenant>.sharepoint.com` hosts, including OneDrive (`<tenant>-my.sharepoint.com`), and does not follow redirects. Allow outbound HTTPS to those storage hosts.

A local `ClientSecret` setup or developer login cannot authenticate these downloads. Test in a managed-identity-enabled environment. A different deployment would need to implement a supported bot credential such as a certificate or federated identity, not reuse the SSO secret.

## Deployment Steps

1. **Navigate to the teams directory**: Change to the directory containing the Teams application configuration files for the reference implementation deployment.

    ```bash
    cd ./code/teams
    ```

2. **Update the manifest.json**: Open the `manifest.json` file and update the following fields to match your deployment:

    | Property                                 | Description |
    |------------------------------------------|-------------|
    | `id`                                     | Use the Microsoft App ID from Azure Bot -> Settings -> Configuration for a new deployment. Keep the installed app ID for upgrades. |
    | `copilotAgents.customEngineAgents[0].id` | Match `bots[0].botId` and keep `type: "bot"`. |
    | `bots[0].botId`                          | Use the Azure Bot Microsoft App ID. Keep `scopes: ["personal", "copilot"]` and `supportsFiles: true`. |
    | `webApplicationInfo`                     | Keep the separate SSO app's client ID and Application ID URI. Do not replace them with the managed identity. |
    | `validDomains`                           | Replace the entire first entry with the hostname from the Azure Bot messaging endpoint, for example `myagent.azurewebsites.net`. Keep `token.botframework.com` for SSO. |

3. **Choose the app version before packaging**:

    - **Before January 15, 2027:** Use `2.0.1` for Copilot without the new file permission. Teams rejects packages declaring it before this date. For upgrades, ensure `version` is higher than the installed version.
    - **From January 15, 2027:** Merge the following top-level properties into your configured `manifest.json`. Increase **`version`** from `2.0.1` to `2.1.0` (or a higher version than the installed one). Leave `manifestVersion` at `1.22` and preserve both bot scopes, `permissions` and `webApplicationInfo`:

    ```json
    {
      "version": "2.1.0",
      "authorization": {
        "permissions": {
          "resourceSpecific": [
            {
              "name": "File.ReadSelected.User",
              "type": "Application"
            }
          ]
        }
      }
    }
    ```

    Use only this read-only resource-specific consent (RSC) permission. It applies to files shared with the bot, not all user files. Do not request write access.

4. **Package the Teams App**: Create a fresh ZIP with exactly the following files at the root:

    ```bash
    zip teams-app.zip manifest.json color.png outline.png
    ```

5. **Install or upgrade**: Upload `teams-app.zip` through Teams **Apps > Upload a custom app** or publish it through your organization's app catalog. Install it for personal use. For existing installations, update or reinstall the app with the new package. Deploying the server alone does not enable Copilot or grant RSC.

    For the January file permission upgrade, have users or administrators approve the new permission when prompted. Complete distribution and consent for all installations **before March 1, 2027**.

## Verify the rollout

Check both a new installation and an upgrade.

### Microsoft 365 Copilot

Open Microsoft 365 Copilot in Teams or at [m365.cloud.microsoft](https://m365.cloud.microsoft/). Select the agent by its app name, sign in if prompted and send `/restart` in a new conversation. Confirm the agent replies that the conversation has been reset.

This checks chat routing, not file support. Copilot and Teams share a handler that expects `application/vnd.microsoft.teams.file.download.info` attachments. The `copilot` scope does not guarantee that Copilot sends files in this format.

In Copilot Web, send a plain message, then repeat it with a non-sensitive PDF uploaded locally and again with a PDF selected from OneDrive. Wait for each reply before the next turn and note the send times. After ingestion, compare the incoming JSON with SDK telemetry in Dev Application Insights without displaying message data or identifiers:

```kusto
traces
| where timestamp > ago(30m) and customDimensions.code == "COPILOT_MESSAGE_SHAPE"
| project timestamp, operation_Id, d=customDimensions
| join kind=leftouter (
    traces
    | where timestamp > ago(30m) and customDimensions.code == "ON_MESSAGE"
    | summarize sdkCopilot=countif(customDimensions.channel_id == "msteams:COPILOT") > 0 by operation_Id
) on operation_Id
| join kind=leftouter (
    dependencies
    | where timestamp > ago(30m) and name == "agents.app.download_files"
    | project operation_Id, sdk=toint(customDimensions["activity.attachments.count"])
) on operation_Id
| project timestamp, ageMs=tolong(d.activity_age_ms), d.raw_channel, d.copilot_source,
    sdkCopilot, incoming=toint(d.attachment_count), sdk, d.attachment_types,
    d.entity_count, d.entity_types, d.activity_keys, d.attachment_keys, d.entity_keys,
    d.channel_is_object, d.channel_keys,
    d.activity_file_keys, d.attachment_file_keys, d.entity_file_keys, d.channel_file_keys,
    d.attachment_unknown_types, d.entity_unknown_types, d.activity_unknown_keys,
    d.attachment_unknown_keys, d.entity_unknown_keys, d.channel_unknown_keys, d.shape_truncated
| order by timestamp asc
```

The trace covers `message` activities on both supported Teams routes. `explicit` means the incoming channel was `msteams:COPILOT`. For `msteams`, SDK 1.11 uses the first `ProductInfo` entity (case-insensitive type) with `id` set to `COPILOT` to derive that channel. Compare `productInfo`, `other_product` or `not_detected` with `sdkCopilot` to spot unexpected normalization. A blank `sdkCopilot` means no matching handler trace. `ageMs` measures receipt time minus the activity timestamp, not response time. Clock skew can make it negative; missing, invalid or timezone-free timestamps leave it blank.

Zero incoming attachments means none arrived in the array; a positive incoming count but zero in the SDK suggests loss during processing. A blank SDK count means no matching measurement, not zero. Counts of `-1` indicate malformed arrays. Compare `*_file_keys` for alternate reference metadata (key presence only, not proof of a usable file). Only allowlisted names and types appear; unknowns are counted. If `shape_truncated` is true, sampled details may be incomplete, but array lengths are exact.

### Teams personal chat

Send a non-sensitive PDF in a personal chat with the bot and ask about its contents. In Application Insights, inspect successful downloads without collecting file URLs, authorization headers or document contents:

```kusto
traces
| where tostring(customDimensions.code) == "TEAMS_FILE_DOWNLOADED"
| summarize downloads=count() by mode=tostring(customDimensions.auth_mode), hasTempauth=tostring(customDimensions.has_tempauth)
```

`bearer` means the bot sent a managed identity token for `https://<exact download host>/.default`. Confirm a successful `bearer` download with `hasTempauth=false` when Teams supplies such a link. A successful chat response alone, or a URL that still contains `tempauth`, does not prove the server required the token. Never edit a signed URL to test this.

`tempauth` means token acquisition failed and the original URL allowed the temporary unauthenticated request. Investigate the identity configuration before cutover. This fallback stops at **00:00 UTC on March 1, 2027**. HTTP failures never trigger a retry without authorization. For 401/403 check the bot identity, tenant, package version, sharing and RSC consent; for expired links, attach the file again.
