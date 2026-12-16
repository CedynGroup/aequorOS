<#ftl output_format="HTML">
<#import "template.ftl" as layout>
<@layout.emailLayout title=msg("emailVerificationSubject") preheader=msg("aqVerifyPreheader")>
<@layout.card
  heading=msg("aqVerifyHeading")
  greeting=layout.greeting()
  paragraphs=[msg("aqVerifyIntro")]
  actionLabel=msg("aqVerifyAction")
  actionUrl=link
  notes=[msg("aqLinkExpiry", linkExpirationFormatter(linkExpiration)), msg("aqVerifyIgnore")] />
</@layout.emailLayout>
