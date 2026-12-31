#vim:shiftwidth=2:expandtab

from ..templateCommon import  *

from authlibs import accesslib
import stripe
import qrcode,io
from datetime import datetime,timedelta
from dateutil.relativedelta import relativedelta
from ..membership import createMissingMemberAccounts
import calendar
import json
import pickle
import re
import socket
import redis
import hashlib
import base64
from pytz import UTC
from flask import make_response
from .signup import addMember

blueprint = Blueprint("gift", __name__, template_folder='templates', static_folder="static",url_prefix="/gift")

# Purchase or Redeem Gift Memberships

def sanistring(str):
    if str is None:
        return ""
    return str.strip()


def _is_valid_gift_payment_intent(pi):
    """Verify that a Stripe PaymentIntent is a paid, genuine gift membership purchase."""
    if not pi or pi.get('status') != 'succeeded':
        return False
    md = pi.get('metadata') or {}
    desc = pi.get('description') or ''
    if 'recipient' in md or 'giftfrom' in md or desc.startswith('Gift Membership'):
        return True
    return False


@blueprint.route('/gift_payment', methods=['GET','POST'])
def gift_payment():
    try:
        r = redis.Redis()
        debug = "gift_payment\n"
        for (k,v) in request.form.items():
            debug += f"Form Key: {k} Value {v}\n"
        for (k,v) in request.args.items():
            debug += f"Args Key: {k} Value: {v}\n"

        discounts=[]
        line_item = {
                    "price": "3mogift",
                    "quantity": 1,
                }

        recipname = ""
        if request.form.get("gift_to") is not None:
            recipname = request.form.get("gift_to")

        giftfrom = ""
        if request.form.get("gift_from") is not None:
            giftfrom = request.form.get("gift_from")

        customtext = ""
        if recipname != "":
            customtext = "Gift membership for "+recipname
        
        stripe.api_key = current_app.config['globalConfig'].Config.get('Stripe','token')
        baseurl = current_app.config['globalConfig'].Config.get('General','baseurl')
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            customer_email=request.form.get("email"),
            line_items=[ line_item ],
            mode="payment",
            custom_text={"submit":{"message":f"Enter YOUR information above. {customtext}"}},
            payment_intent_data={
                "metadata": {
                    "recipient":recipname,
                    "giftfrom":giftfrom
                    },
                "description": f"Gift Membership for {recipname}"
                },
            discounts = discounts,
            success_url=baseurl+url_for('gift.gift_postpay')+"?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=baseurl+url_for('gift.gift_failure')
        )
        logger.warning("FORM DATA: "+str(request.form.items()))
        logger.warning("SESSION INFO: "+str(session))
        logger.warning("Session ID: "+str(session['id']))


        sessiondata = {
                "gift_from":request.form.get("gift_from"),
                "phone":request.form.get("phone"),
                "email":request.form.get("email"),
                "gift_to":request.form.get("gift_to"),
                "to_email":request.form.get("to_email")
                }
                
        r.set("checkoutsession/"+session['id'],json.dumps(sessiondata))
        r.expire("checkoutsession/"+session['id'],3600)
    except BaseException as e:
        flash(f"Error: {e}",'danger')
        return redirect(url_for("gift.gift"))

    return redirect(session.url, code=303)

@blueprint.route('/success', methods=['GET','POST'])
def success():
    debug = "SUCCESS\n"
    for (k,v) in request.form.items():
        debug += f"Form Key: {k} Value {v}\n"
    for (k,v) in request.args.items():
        debug += f"Args Key: {k} Value: {v}\n"

    return render_template('debug.html',debug=debug)

@blueprint.route('/failure', methods=['GET','POST'])
def failure():
    debug = "FAILURE\n"
    for (k,v) in request.form.items():
        debug += f"Form Key: {k} Value {v}\n"
    for (k,v) in request.args.items():
        debug += f"Args Key: {k} Value: {v}\n"

    return render_template('debug.html',debug=debug)

@blueprint.route('/gift_failure', methods=['GET','POST'])
def gift_failure():
    debug = "GIFT FAILURE\n"
    for (k,v) in request.form.items():
        debug += f"Form Key: {k} Value {v}\n"
    for (k,v) in request.args.items():
        debug += f"Args Key: {k} Value: {v}\n"

    return render_template('debug.html',debug=debug)

@blueprint.route('/gift_postpay', methods=['GET','POST'])
def gift_postpay():
    # Just display the message. If we needed anything custom,
    # We could have used the session id w/ Redis

    opts={'isError': False}
    debug=""
    try:
        stripe.api_key = current_app.config['globalConfig'].Config.get('Stripe','token')
        checkout_session_id = request.args.get('session_id')
        checkout_session = stripe.checkout.Session.retrieve(checkout_session_id)
        r = redis.Redis()
        ses = r.get("checkoutsession/"+checkout_session['id'])
        if ses is None:
            debug += "No session data"
            return render_template('debug.html',"Session has expired")
        sessiondata = json.loads(ses)
        debug += "Session data: "+ses.decode('utf8')+"\n"
        opts['code'] = checkout_session['payment_intent']
        # Do we need this?!
        #opts['gift_to'] = sessiondata['gift_to']
        opts['email'] = sessiondata['email']
    except:
        opts['isError'] = True
    #debug+="Checkout Session:\n"+str(checkout_session)+"\n"
    return render_template('gift_post.html',debug=debug, **opts)

# Process user form to redeem a membership
@blueprint.route('/redeem_activate/<string:code>', methods=['GET','POST'])
@blueprint.route('/redeem_activate', methods=['POST','GET'])
def redeem_activate(code=None):

    debug="Redeem Activate\n"
    if code is None:
        code = request.form.get("code")

    if (code is None) or (code == "") or (not code.startswith("pi_")):
            flash ('Please specify a valid activation code',"danger")
            return redirect(url_for("gift.redeem"))

    stripe.api_key = current_app.config['globalConfig'].Config.get('Stripe','token')
    debug += f"Redeem code: {code}\n"

    firstname = authutil.sanitize_name(request.form.get("firstname"))
    lastname = authutil.sanitize_name(request.form.get("lastname"))
    email = sanistring(request.form.get("email"))
    phone = sanistring(request.form.get("phone"))
    debug += "Name: {firstname} {lastname} Phone: {phone} Email: {email}\n"

    pattern = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"
    if (re.match(pattern, email) is None):
        flash ('Please specify a valid email address',"danger")
        return redirect(url_for("gift.redeem",code=code))

    pattern = r"^\d\d\d-\d\d\d-\d\d\d\d$"
    if (re.match(pattern, phone) is None):
        flash ('Please specify a valid phone number with area code in the form of XXX-XXX-XXXX',"danger")
        return redirect(url_for("gift.redeem",code=code))

    if (email == "" ) or (firstname == "") or (lastname ==""):
        flash ('Please enter all fields',"danger")
        return redirect(url_for("gift.redeem",code=code))


    # Re-Verify that gift purchase is valid and has not been redeemed
    try:
        pi = stripe.PaymentIntent.retrieve(code)
        md = pi.get('metadata') or {}
        debug += "\n\n"+str(md)

        if not _is_valid_gift_payment_intent(pi):
            flash('The specified redemption code is not a valid paid gift membership. If you believe you have received this message in error, please email info@makeitlabs.com for help.', 'danger')
            return redirect(url_for("gift.redeem"))

        if 'activated' in md:
            flash ('This gift membership has already been activated. if you believe you have received this message in error, please email info@makeitlabs.com for help.','danger')
            return redirect(url_for("gift.redeem"))

    except stripe.error.InvalidRequestError as e:
        flash ("The specified redemption code does not exist.  If you believe you have received this message in error, please email info@makeitlabs.com for help.",'danger')
        return redirect(url_for("gift.redeem"))

    except BaseException as e:
        flash (f"\nError getting code (2): {e} {type(e)}","danger")
        return redirect(url_for("gift.redeem"))

    # Acquire a short-lived lock and mark the PaymentIntent as activating BEFORE
    # creating the subscription/member to prevent concurrent double-redemption.
    r = redis.Redis()
    lock_key = f"gift_redeem_lock/{code}"
    if not r.set(lock_key, "1", nx=True, ex=60):
        flash('This gift membership is currently being activated. Please wait a moment and check your email.', 'warning')
        return redirect(url_for("gift.redeem"))

    try:
        stripe.PaymentIntent.modify(
            code,
            metadata={"activated": f"Pending for {firstname} {lastname}"},
        )
    except BaseException as e:
        r.delete(lock_key)
        logger.error(f"Could not lock Gift Purchase {code} as activating: {e}")
        flash("Could not process gift redemption right now. Please try again or email info@makeitlabs.com for help.", "danger")
        return redirect(url_for("gift.redeem"))

    fullname = f"{firstname} {lastname}"
    # Create new Customer
    try:
        customer = stripe.Customer.create(
          name=fullname,
          email=email,
          phone=phone,
          description=fullname
        )
    except BaseException as e:
        try:
            stripe.PaymentIntent.modify(code, metadata={"activated": ""})
        except BaseException:
            pass
        r.delete(lock_key)
        flash (f"\nError creating customer: {e}","danger")
        return redirect(url_for("gift.redeem"))

    # Create Subscription
    # We make gift recipients enter credit card - We probably SHOULD just use
    # checkout API instead, then do low-level creation on success of that
    try:
        three_months_from_now = datetime.now() + relativedelta(months=3, days=-1)
        cancel_timestamp = int(three_months_from_now.timestamp())
        sub = stripe.Subscription.create(
            customer=customer,
            cancel_at=cancel_timestamp,
            metadata= {
                      "emails": email,
                      "names": fullname
                },
            items = [
                {
                    "price": "hobbyist",
                    "discounts": [
                        {
                            "coupon":"3mogift",
                        }
                        ],
                    "metadata": {
                      "emails": email,
                      "names": fullname
              }
                    }
                ],
        )
    except BaseException as e:
        try:
            stripe.PaymentIntent.modify(code, metadata={"activated": ""})
        except BaseException:
            pass
        r.delete(lock_key)
        flash (f"\nError creating subscription: {e}","danger")
        return redirect(url_for("gift.redeem"))

    # TODO - Check that email is unique! Fail if not!!!!
    (s,mm) = addMember(sub,"hobbyist",firstname,lastname,email)

    db.session.commit()
    isTest = socket.gethostname()  == "staging"
    createMissingMemberAccounts([mm],isTest=isTest)
    debug += "isTest is {isTest}\n"

    # Mark gift purchase as Redeemed
    try:
        stripe.PaymentIntent.modify(
            code,
            metadata={"activated": f"SubID: {sub.id} for {firstname} {lastname}"},
        )
    except BaseException as e:
        logger.error(f"Could not mark Gift Purchase as activated: {e}")

    # Have Customer update Card on File
    baseurl = current_app.config['globalConfig'].Config.get('General','baseurl')
    session = stripe.checkout.Session.create(
        customer = customer.id,
        payment_method_types=["card"],
        mode="setup",
        success_url=baseurl+url_for('gift.redeem_success')+"?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=baseurl+url_for("gift.redeem")
    )

    r = redis.Redis()
    sessiondata={'email':email}
    r.set("checkoutsession/"+session['id'],json.dumps(sessiondata))
    r.expire("checkoutsession/"+session['id'],3600)
    return redirect(session.url, code=303)

    #return render_template('complete.html',debug=debug,email=email,mtype="hobbyist")
    #return render_template('debug.html',debug=debug)

@blueprint.route('/redeem_success', methods=['GET','POST'])
def redeem_success():
    # Just display the message. If we needed anything custom,
    # We could have used the session id w/ Redis

    opts={'isError': False}
    debug=""
    try:
        stripe.api_key = current_app.config['globalConfig'].Config.get('Stripe','token')
        checkout_session_id = request.args.get('session_id')
        checkout_session = stripe.checkout.Session.retrieve(checkout_session_id)
        r = redis.Redis()
        ses = r.get("checkoutsession/"+checkout_session['id'])
        if ses is None:
            debug += "No session data"
            return render_template('debug.html',"Session has expired")
        sessiondata = json.loads(ses)
    except BaseException as e:
        print (f"REDEEM SUCCESS ERROR {e}")
    return render_template('redeem_success.html',debug=debug)

@blueprint.route("/redeem",methods=['POST','GET'])
@blueprint.route("/redeem/<string:code>",methods=['GET','POST'])
def redeem(code=None):
    if 'code' in request.form:
        code = request.form.get('code')
    code = request.args.get('code',code)
    if code is None or code == "":
        flash("Enter Redeem Code")
        return render_template('redeem_code.html')
    stripe.api_key = current_app.config['globalConfig'].Config.get('Stripe','token')
    debug=f"code = {code}"
    try:
        pi = stripe.PaymentIntent.retrieve(code)
        md = pi.get('metadata') or {}
        recip = "New Member"
        if 'recipient' in md:
            recip = md['recipient']
        debug += "\n\n"+str(md)

        if not _is_valid_gift_payment_intent(pi):
            flash('The specified redemption code is not a valid paid gift membership. If you believe you have received this message in error, please email info@makeitlabs.com for help.', 'danger')
            return redirect(url_for("gift.redeem"))

        if 'activated' in md:
            flash ('This gift membership has already been activated. if you believe you have received this message in error, please email info@makeitlabs.com for help.','danger')
            return redirect(url_for("gift.redeem"))

        return render_template('redeem.html',gift_to=recip,debug=debug,code=code)
    except stripe.error.InvalidRequestError as e:
        flash ("The specified redemption code does not exist.  If you believe you have received this message in error, please email info@makeitlabs.com for help.",'danger')
        return redirect(url_for("gift.redeem"))

    except BaseException as e:
        debug += f"\nError getting code: {e} {type(e)}"

    debug += "\n\nPlease email info@makeitlabs.com for more assitance"
    return render_template('debug.html',debug=debug)

@blueprint.route("/qrcode/<string:code>")
def qr(code):
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=10, border=4)
    baseurl = current_app.config['globalConfig'].Config.get('General','baseurl')
    qr.add_data(baseurl+url_for("gift.redeem",code=code))
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    byte_data = buffer.getvalue()
    response = make_response(byte_data)
    response.headers['Content-Type'] = 'image/png'
    return response

# First entry: Purchase Gift Membership
@blueprint.route('/', methods=['GET','POST'])
def gift():

    debug = "DEBUG\n"
    for (k,v) in request.form.items():
        debug += f"Form Key: {k} Value {v}\n"
    for (k,v) in request.args.items():
        debug += f"Args Key: {k} Value: {v}\n"

    return render_template('gift.html',debug=debug)


def get_gift_memberships():
    """Fetch purchased gift memberships from Stripe and their redemption status."""
    gifts = []
    error_msg = None
    try:
        stripe.api_key = current_app.config['globalConfig'].Config.get('Stripe', 'token')
        pis = [
            pi
            for pi in stripe.PaymentIntent.search(
                query='-metadata["recipient"]:null OR -metadata["giftfrom"]:null OR -metadata["activated"]:null',
                expand=["data.latest_charge"],
                limit=100,
            ).auto_paging_iter()
            if pi.get('status') == 'succeeded'
        ]
        pis.sort(key=lambda p: p.get('created', 0), reverse=True)

        sub_ids = []
        parsed_pis = []
        for pi in pis:
            md = pi.get('metadata') or {}
            activated = md.get('activated', '')
            sub_id = None
            if activated:
                m = re.search(r'(sub_[A-Za-z0-9]+)', activated)
                if m:
                    sub_id = m.group(1)
                    sub_ids.append(sub_id)
            parsed_pis.append((pi, md, activated, sub_id))

        subs_by_subid = {}
        if sub_ids:
            rows = (
                db.session.query(Subscription, Member)
                .outerjoin(Member, Subscription.member_id == Member.id)
                .filter(Subscription.subid.in_(sub_ids))
                .all()
            )
            for sub_rec, mem_rec in rows:
                subs_by_subid[sub_rec.subid] = (sub_rec, mem_rec)

        for pi, md, activated, sub_id in parsed_pis:
            charge = pi.get('latest_charge') if isinstance(pi.get('latest_charge'), dict) else None
            if not charge and isinstance(pi.get('charges'), dict) and pi['charges'].get('data'):
                charge = pi['charges']['data'][0]

            gift_from = (md.get('giftfrom') or '').strip()
            billing_name = ((charge or {}).get('billing_details') or {}).get('name') or ''
            purchaser_email = pi.get('receipt_email') or ((charge or {}).get('billing_details') or {}).get('email') or ''
            purchaser = gift_from or billing_name or purchaser_email or 'Unknown'

            recipient = (md.get('recipient') or '').strip()
            if not recipient:
                desc = pi.get('description') or ''
                if desc.startswith('Gift Membership for '):
                    recipient = desc[len('Gift Membership for '):].strip()

            created_ts = pi.get('created')
            purchase_date = datetime.fromtimestamp(created_ts).strftime('%Y-%m-%d %H:%M') if created_ts else ''

            sub_rec, mem_rec = subs_by_subid.get(sub_id, (None, None)) if sub_id else (None, None)
            redeemed = bool(activated)
            redeemed_date = ''
            member_name = ''
            member_username = None
            if sub_rec and sub_rec.created_date:
                redeemed_date = sub_rec.created_date.strftime('%Y-%m-%d %H:%M')
            elif mem_rec and mem_rec.time_created:
                redeemed_date = mem_rec.time_created.strftime('%Y-%m-%d %H:%M')

            if mem_rec:
                member_username = mem_rec.member
                member_name = f"{mem_rec.firstname or ''} {mem_rec.lastname or ''}".strip() or mem_rec.member
            elif activated:
                member_name = activated

            gifts.append({
                'pi_id': pi.get('id'),
                'purchase_date': purchase_date,
                'purchaser': purchaser,
                'purchaser_email': purchaser_email,
                'recipient': recipient,
                'redeemed': redeemed,
                'redeemed_date': redeemed_date,
                'member_name': member_name,
                'member_username': member_username,
                'sub_id': sub_id,
            })
    except BaseException as e:
        error_msg = str(e)
    return gifts, error_msg


@blueprint.route('/list', methods=['GET'])
@login_required
@roles_required(['Admin', 'Finance', 'Useredit'])
def gift_list():
    """Display purchased gift memberships from Stripe and their redemption status."""
    gifts, error_msg = get_gift_memberships()
    if error_msg:
        flash(f"Error loading gift memberships from Stripe: {error_msg}", "danger")

    redeemed_count = sum(1 for g in gifts if g['redeemed'])
    return render_template(
        'gift_list.html',
        gifts=gifts,
        total_count=len(gifts),
        redeemed_count=redeemed_count,
        unredeemed_count=len(gifts) - redeemed_count,
        error_msg=error_msg,
    )


def register_pages(app):
	app.register_blueprint(blueprint)
