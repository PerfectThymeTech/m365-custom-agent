# Deployment of Teams App

This document outlines how to use the Agent through the Microsoft Teams channel.

## Prerequisites

Before proceeding with the deployment, ensure that you have completed the steps outlined in the following documents:
- [Deployment Prerequisites](/docs/DeploymentPrerequisites.md)
- [Deployment of the Baseline infrastructure](/docs/DeploymentBaseline.md)
- [Deployment of Reference Implementation](/docs/DeploymentReferenceImplementation.md)

## File download identity

This bot receives documents in **personal chats** only. The Microsoft 365 Agents SDK handles the activity; the app [downloads the file directly](https://learn.microsoft.com/en-us/microsoftteams/platform/bots/how-to/bots-filesv4#update-an-existing-bot-to-authenticate-file-requests). It does not upload files to Teams.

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
    | `copilotAgents.customEngineAgents[0].id` | Use the Azure Bot Microsoft App ID. |
    | `bots[0].botId`                          | Use the Azure Bot Microsoft App ID. Keep `scopes: ["personal"]` and `supportsFiles: true`. |
    | `webApplicationInfo`                     | Keep the separate SSO app's client ID and Application ID URI. Do not replace them with the managed identity. |
    | `validDomains`                           | Replace with the domain of your web app which you can find in the Azure Portal by opening your `Azure Bot` -> `Settings` -> `Configuration` -> `Messaging endpoint`. The value must have the following format: `https://<your-webapp-name>.azurewebsites.net/api/v1/messages/message`. |

3. **Choose the manifest version before packaging**:

    - **Before January 15, 2027:** Use the default `2.0.0` manifest without the new permission. Teams rejects packages declaring it before this date. The authenticated download code can be deployed separately now.
    - **From January 15, 2027:** Merge the following top-level properties into your configured `manifest.json`. Increase **`version`** from `2.0.0` to `2.1.0` (or a higher version than the installed one). Leave `manifestVersion` at `1.22` and preserve the existing `permissions` and `webApplicationInfo` properties:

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

5. **Install or upgrade**: Upload `teams-app.zip` through Teams **Apps > Upload a custom app** or publish the upgrade through your organization's app catalog. Install it for personal use. Existing installations must receive the updated package; a server deployment alone does not grant RSC. Have users or administrators approve the new permission when prompted. Complete distribution and consent for all installations **before March 1, 2027**.

## Verify the rollout

Send a non-sensitive PDF in a personal chat and ask about its contents. Check both a new installation and an upgrade. In Application Insights, inspect successful downloads without collecting file URLs, authorization headers or document contents:

```kusto
traces
| where tostring(customDimensions.code) == "TEAMS_FILE_DOWNLOADED"
| summarize downloads=count() by mode=tostring(customDimensions.auth_mode), hasTempauth=tostring(customDimensions.has_tempauth)
```

`bearer` means the bot sent a managed identity token for `https://<exact download host>/.default`. Confirm a successful `bearer` download with `hasTempauth=false` when Teams supplies such a link. A successful chat response alone, or a URL that still contains `tempauth`, does not prove the server required the token. Never edit a signed URL to test this.

`tempauth` means token acquisition failed and the original URL allowed the temporary unauthenticated request. Investigate the identity configuration before cutover. This fallback stops at **00:00 UTC on March 1, 2027**. HTTP failures never trigger a retry without authorization. For 401/403 check the bot identity, tenant, package version, sharing and RSC consent; for expired links, attach the file again.
