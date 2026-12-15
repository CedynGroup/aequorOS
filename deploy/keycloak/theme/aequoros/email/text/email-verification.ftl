<#ftl output_format="plainText">
<#if (user.firstName)?has_content>${msg("aqEmailGreetingName", user.firstName)}<#else>${msg("aqEmailGreeting")}</#if>

${msg("aqVerifyIntro")}

${msg("aqVerifyAction")}: ${link}

${msg("aqLinkExpiry", linkExpirationFormatter(linkExpiration))}
${msg("aqVerifyIgnore")}

-- 
${msg("aqEmailFooter")}
