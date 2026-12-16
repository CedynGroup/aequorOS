<#ftl output_format="HTML">
<#import "template.ftl" as layout>
<@layout.emailLayout title=msg("passwordResetSubject") preheader=msg("aqResetPreheader")>
<@layout.card
  heading=msg("aqResetHeading")
  greeting=layout.greeting()
  paragraphs=[msg("aqResetIntro")]
  actionLabel=msg("aqResetAction")
  actionUrl=link
  notes=[msg("aqLinkExpiry", linkExpirationFormatter(linkExpiration)), msg("aqResetIgnore")] />
</@layout.emailLayout>
