from tamara.payments.pages import get_result_context

no_cache = 1


def get_context(context):
	return get_result_context(context, "failure")
