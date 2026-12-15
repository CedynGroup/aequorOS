<#ftl output_format="HTML">
<#--
  AequorOS email frame. The look follows the platform's notification emails
  (backend/app/notifications/templates/base.html): navy header with the wordmark,
  white body, light footer. Inline styles and tables only, for mail clients.
-->
<#assign aqFont = "-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif">

<#macro emailLayout title="" preheader="">
<!DOCTYPE html>
<html lang="${locale.language}" dir="${(ltr)?then('ltr','rtl')}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>${title}</title>
</head>
<body style="margin:0;padding:0;background-color:#EEF1F6;-webkit-text-size-adjust:100%;">
<#if preheader?has_content><div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">${preheader}</div></#if>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#EEF1F6;">
  <tr>
    <td align="center" style="padding:32px 16px;">
      <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;">
        <tr>
          <td style="background-color:#0B1220;border-radius:12px 12px 0 0;padding:24px 32px;font-family:Georgia,'Times New Roman',serif;font-size:24px;line-height:28px;color:#FFFFFF;font-weight:bold;letter-spacing:0.2px;">AequorOS<span style="color:#4F7DF3;">.</span></td>
        </tr>
        <tr>
          <td style="background-color:#FFFFFF;padding:0;">
            <#nested>
          </td>
        </tr>
        <tr>
          <td style="background-color:#F7F8FB;border-radius:0 0 12px 12px;border-top:1px solid #E3E7EF;padding:20px 32px;font-family:${aqFont?no_esc};font-size:12px;line-height:18px;color:#6B7689;">
            ${msg("aqEmailFooter")}
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>
</body>
</html>
</#macro>

<#-- One message: heading, paragraphs, optional steps, a button, then small print. -->
<#macro card heading greeting="" paragraphs=[] steps=[] actionLabel="" actionUrl="" notes=[]>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
  <tr><td style="height:4px;background-color:#3B6FE0;font-size:0;line-height:0;">&nbsp;</td></tr>
  <tr>
    <td style="padding:28px 32px 8px 32px;font-family:${aqFont?no_esc};">
      <h1 style="margin:0;font-size:22px;line-height:30px;font-weight:600;color:#0B1220;">${heading}</h1>
    </td>
  </tr>
  <tr>
    <td style="padding:12px 32px 0 32px;font-family:${aqFont?no_esc};font-size:15px;line-height:24px;color:#2A3447;">
      <#if greeting?has_content><p style="margin:0 0 12px 0;">${greeting}</p></#if>
      <#list paragraphs as paragraph><p style="margin:0 0 12px 0;">${paragraph}</p></#list>
    </td>
  </tr>
  <#if steps?has_content>
  <tr>
    <td style="padding:4px 32px 0 32px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #E3E7EF;border-radius:8px;">
        <#list steps as step>
        <tr>
          <td style="padding:10px 0 10px 16px;<#sep>border-bottom:1px solid #EEF1F6;</#sep>font-family:${aqFont?no_esc};font-size:13px;line-height:20px;color:#3B6FE0;font-weight:600;width:28px;vertical-align:top;">${step?counter}</td>
          <td style="padding:10px 16px 10px 0;<#sep>border-bottom:1px solid #EEF1F6;</#sep>font-family:${aqFont?no_esc};font-size:14px;line-height:20px;color:#0B1220;vertical-align:top;">${step}</td>
        </tr>
        </#list>
      </table>
    </td>
  </tr>
  </#if>
  <#if actionUrl?has_content>
  <tr>
    <td style="padding:28px 32px 4px 32px;">
      <table role="presentation" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="background-color:#3B6FE0;border-radius:8px;">
            <a href="${actionUrl}" style="display:inline-block;padding:12px 22px;font-family:${aqFont?no_esc};font-size:15px;line-height:20px;font-weight:600;color:#FFFFFF;text-decoration:none;">${actionLabel} &rarr;</a>
          </td>
        </tr>
      </table>
    </td>
  </tr>
  <tr>
    <td style="padding:8px 32px 0 32px;font-family:${aqFont?no_esc};font-size:12px;line-height:18px;color:#6B7689;">
      ${msg("aqEmailPasteLink")} <a href="${actionUrl}" style="color:#3B6FE0;word-break:break-all;">${actionUrl}</a>
    </td>
  </tr>
  </#if>
  <#if notes?has_content>
  <tr>
    <td style="padding:20px 32px 0 32px;font-family:${aqFont?no_esc};font-size:13px;line-height:20px;color:#6B7689;">
      <#list notes as note><p style="margin:0 0 8px 0;">${note}</p></#list>
    </td>
  </tr>
  </#if>
  <tr><td style="height:28px;font-size:0;line-height:0;">&nbsp;</td></tr>
</table>
</#macro>

<#function greeting>
  <#if (user.firstName)?has_content>
    <#return msg("aqEmailGreetingName", user.firstName)>
  </#if>
  <#return msg("aqEmailGreeting")>
</#function>
