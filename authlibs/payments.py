#!/usr/bin/env python
"""
Payment abstraction layer

This module is intended to load appropriate payment system-specific libs
and use them to complete Payment-related operations.

"""

#import .pinpayments as pinpay
#import stripe_pay
from . import stripe_pay
import datetime
from . import utilities
from . import dbutil
from . import init
from . import membership
from sqlalchemy import func
from authlibs.db_models import db, Member, Resource, AccessByMember, Tool, Logs, UsageLog, Subscription

from . import config
import sys

import logging
logger = logging.getLogger(__name__)

setupDone = False
_pre_sync_active_members = None
_pre_sync_member_status = None

def is_sub_active(sub, now=None):
    """Check if a subscription record is considered active in the payment system.
    Treat 'past_due' / 'unpaid' as still active (pending Stripe retry) so that
    temporary card-retry cycles do not trigger false cancel/activate events,
    and 'Canceled' is logged only when the subscription actually becomes canceled.
    """
    if not sub:
        return False
    act = str(sub.active).strip().lower()
    if act in ('true', '1') or 'past_due' in act or 'unpaid' in act:
        return True
    return False

def snapshot_active_members():
    """Snapshot member IDs who currently have an active subscription before payment sync,
    along with their exact pre-sync status string so we can distinguish payment-failure
    cancellations (past_due -> canceled) from explicit cancellations (true -> canceled).
    """
    global _pre_sync_active_members, _pre_sync_member_status
    now = datetime.datetime.utcnow()
    try:
        subs = Subscription.query.filter(Subscription.member_id != None).all()
        _pre_sync_active_members = set(s.member_id for s in subs if is_sub_active(s, now))
        _pre_sync_member_status = {}
        for s in subs:
            act = str(s.active).strip().lower()
            # If a member has multiple sub records, prefer an active/past_due status over canceled
            if s.member_id not in _pre_sync_member_status or is_sub_active(s, now):
                _pre_sync_member_status[s.member_id] = act
        logger.info("Snapshotted %d active members before payment update" % len(_pre_sync_active_members))
    except BaseException as e:
        logger.warning("Could not snapshot active members before payment update: %s" % str(e))
        _pre_sync_active_members = None
        _pre_sync_member_status = None

def get_pre_sync_active_members():
    global _pre_sync_active_members
    return _pre_sync_active_members

def get_pre_sync_member_status():
    global _pre_sync_member_status
    return _pre_sync_member_status or {}

def clear_pre_sync_active_members():
    global _pre_sync_active_members, _pre_sync_member_status
    _pre_sync_active_members = None
    _pre_sync_member_status = None


def getLastUpdatedDate():
	return db.session.query(func.max(Subscription.updated_date)).scalar()

def testPaymentSystems(modules=None):
    if modules is None:
        modules = config.payments['modules'].split(",")
    status = {}
    for m in modules:
        if m == 'pinpayments':
            logger.info("Testing Pinpayments..")
            status['pinpayments'] = pinpay.selftest()
        elif m == 'stripe':
            logger.info("Testing Stripe")
            status['stripe'] = stripe_pay.selftest()
        else:
            raise RuntimeError('Invalid payment system defined')
            return False
    for k in status:
      if status[k] == False:
        return False
    return True

def getSubscriptions(module=None):
    """Call the appropriate payment system module to get subscribers in JSON format"""
    if module == "pinpayments":
        return pinpay.getSubscriptionsJSON()
    elif module == "stripe":
        return stripe_pay.getSubscriptionsJSON()
    else:
        raise RuntimeError('Invalid payment system (%s) defined in INI file' % module)

def filterSubscriptions(subscriptions):
    """Filter JSON list of subscriptions into categories (valid,err_(email|plan|expired)) based on rules"""
    noemail = list()
    notactive = list()
    noplan = list()
    nouserid = list()
    validsubs = list()
    for sub in subscriptions:
        valid = True
        if not sub['email']:
            noemail.append(sub)
            logger.debug("No email for: %s" % sub)
            valid = False
        if valid and not sub['plantype']:
            logger.debug("No plan for: %s" % sub)
            noplan.append(sub)
            valid = False
        if valid and not sub['name']:
            logger("No name for: %s" % sub)
            nouserid.append(sub)
            valid = False
        if valid:
            validsubs.append(sub)
            if not _isFutureDate(sub['expires']):
                notactive.append(sub)
    return {'valid': validsubs, 'err_email': noemail, 'err_plan': noplan, 'err_expired': notactive, 'err_userid': nouserid}

def filterSubscriptions2(subscriptions):
    """Filter JSON list of subscriptions into categories (valid,err_(email|plan|expired)) based on rules"""
    noemail = list()
    notactive = list()
    noplan = list()
    nouserid = list()
    validsubs = list()
    for sub in subscriptions:
        if not sub['metadata']:
            print("MISSING META!")
        # Active or Trial Period
        if sub('status') in ['active','trialing']:
            validsubs.append(sub)
        elif sub('status') in ['past_due','unpaid']:
            print("Customer is Past due or Unpaid: %s (%s)" % (sub['metadata']['names'],sub['id']))
        else:
            print("Customer is cancelled or otherwise invalid: %s  (%s, %s)" % (sub['id'],sub['metadata']['names'],sub['id']))

def writeSubscribersTextfile(subs,filename):
    f = open(filename,'w')
    for sub in subs:
        print (sub,file=f)
    f.close()

def old_updatePaymentsData():
   subs = getSubscriptions(paysystem)
   fsubs = filterSubscriptions(subs)
   clearPaymentData('pinpayments')
   _addPaymentData(fsubs['valid'],'pinpayments')

# TODO: Update this for Stripe options
def chargeFee(module,memberid,name,group,description,amount):
    """Immediately apply a fee to the user's account"""
    if module == "pinpayments":
        force = True
        return pinpay.chargeFee(memberid,name,group,description,amount,force)
    else:
        raise RuntimeError('Invalid payment module')

def _isFutureDate(d):
      if (d > datetime.datetime.utcnow()):
         return True
      else:
         return False

def _selfTest():
    if testPaymentSystems():
        for module in config.payments['modules'].split(","):
            logger.info("Payment System is Active, module is %s" % module)
            subs = getSubscriptions(module)
            logger.info("Subscriptions: %d" % len(subs))
            fsubs = filterSubscriptions(subs)
            validsubs = len(fsubs['valid'])
            inactive = len(fsubs['err_expired'])
            active = validsubs - inactive
            logger.info("VALID SUBSCRIPTIONS (TOTAL): %d" % validsubs)
            logger.info(" Active: %d  Inactive: %d" % (active,inactive))
            logger.info("Sanity check:: ERR_EMAIL: %d" % len(fsubs['err_email']))
            logger.info("Sanity check:: ERR_PLAN: %d" % len(fsubs['err_plan']))
            logger.info("Sanity check:: ERR_USERID: %d" % len(fsubs['err_userid']))
            logger.info("Sanity check:: ERR_EXPIRED: %d" % len(fsubs['err_expired']))

            writeSubscribersTextfile(subs,"/tmp/subscriptions.txt")
            writeSubscribersTextfile(fsubs['err_email'],'/tmp/err_email.txt')
            writeSubscribersTextfile(fsubs['err_userid'],'/tmp/err_userid.txt')
            writeSubscribersTextfile(fsubs['err_expired'],'/tmp/err_expired.txt')
            writeSubscribersTextfile(fsubs['err_plan'],'/tmp/err_plan.txt')
    else:
        logger.error("Payment system is not responding")
        return False

def setupPaymentSystems():
    global setupDone
    if setupDone:
      return
    for module in config.payments['modules'].split(","):
        if module == 'pinpayments':
            logger.info("Pinpayments module enabled")
            pinpay.setupPinpayments()
        elif module == 'stripe':
            logger.info("Stripe module enabled")
            stripe_pay.setupStripe()
        else:
            raise RuntimeError('Invalid payment system used')
    setupDone = True

def clearPaymentData(module):
    if module in ['pinpayments','stripe']:
        logger.info("Clearing payment data for %s" % module)
        dbutil._clearPaymentData(module)
    else:
        logger.error("Invalid payment module specified")

def clearSubscriptionData(module):
    if module in ['pinpayments','stripe']:
        logger.info("Clearing subscription data for %s" % module)
        dbutil._clearSubscriptionData(module)
    else:
        logger.error("Invalid payment module specified")

def addSubscriptionData(subs,module):
    if module in ['pinpayments','stripe']:
        logger.info("Updating Subscription data with valid subscribers from %s" % module)
        dbutil._addSubscriptionData(subs,module)
    else:
        logger.error("Invalid payment module specified")

def updatePaymentData(modules=None):
    setupPaymentSystems()
    snapshot_active_members()
    if modules is None:
        modules = config.payments['modules']
    for module in modules.split(","):
        logger.info("Module: %s" % module)
        subs = getSubscriptions(module)
        fsubs = filterSubscriptions(subs)
        # Snapshot existing subscription -> member_id links before clearing so
        # nightly sync never drops an already-linked member association.
        existing_subs = Subscription.query.filter(
            Subscription.paysystem == module,
            Subscription.member_id != None
        ).all()
        links_by_subid = {}
        links_by_membership = {}
        for es in existing_subs:
            if es.subid:
                links_by_subid[(es.subid, (es.name or '').strip().lower(), (es.email or '').strip().lower())] = es.member_id
            if es.membership:
                links_by_membership[es.membership] = es.member_id

        # Also map existing Member.membership -> Member.id so a subscription
        # whose membership string explicitly belongs to a Member is never
        # mis-restored to a different member on a shared multi-person sub.
        member_by_membership = {
            m.membership: m.id
            for m in Member.query.filter(Member.membership != None).all()
            if m.membership
        }

        # TODO - Make sure retrieval and filtering is working
        clearSubscriptionData(module)
        addSubscriptionData(fsubs['valid'],module)

        restored = 0
        candidates_by_mid = {}
        for ns in Subscription.query.filter(
            Subscription.paysystem == module,
            Subscription.member_id == None
        ).all():
            mid = None
            if ns.membership:
                mid = member_by_membership.get(ns.membership)
            if mid is None and ns.membership:
                mid = links_by_membership.get(ns.membership)
            if mid is None:
                mid = links_by_subid.get((ns.subid, (ns.name or '').strip().lower(), (ns.email or '').strip().lower()))
            if mid is not None:
                candidates_by_mid.setdefault(mid, []).append(ns)

        for mid, cand_subs in candidates_by_mid.items():
            # If multiple subscriptions matched this member (e.g. old canceled sub
            # + new reactivated sub), pick only the single best subscription:
            # active first, then latest expires_date, then latest created_date.
            best_sub = max(
                cand_subs,
                key=lambda s: (
                    is_sub_active(s),
                    s.expires_date or datetime.datetime.min,
                    s.created_date or datetime.datetime.min,
                ),
            )
            best_sub.member_id = mid
            restored += 1
            m_rec = Member.query.filter(Member.id == mid).one_or_none()
            if m_rec and m_rec.alt_email and best_sub.email and m_rec.alt_email.strip().lower() != best_sub.email.strip().lower():
                logger.warning("Restored subscription %s (%s, %s) to member %s (id=%s) whose alt_email is '%s'" %
                               (best_sub.subid, best_sub.name, best_sub.email, m_rec.member, m_rec.id, m_rec.alt_email))
            if best_sub.membership and m_rec and m_rec.membership != best_sub.membership:
                other_owner = member_by_membership.get(best_sub.membership)
                if other_owner is None or other_owner == mid:
                    if m_rec.membership in member_by_membership:
                        del member_by_membership[m_rec.membership]
                    m_rec.membership = best_sub.membership
                    member_by_membership[best_sub.membership] = mid
        if restored:
            logger.info("Restored %d existing subscription->member links for %s" % (restored, module))


## Call with python ./authserver.py --command updatepayments instead

def cli_updatepayments(cmd,**kwargs):
        setupPaymentSystems()
        #_selfTest()
        # Fee charging, until we fix it..
        # Bill S
        #pinpay.chargeFee('4658001','WorkspaceRental','Rental for Mar','Workspace',"0.01","yes")
        # Nat DONE
        #pinpay.chargeFee('18005','WorkspaceRental','Rental for June','Workspace',"160","yes")
        # Mark P DONE
        #pinpay.chargeFee('5689154616688640','WorkspaceRental','Rental for Apr','Workspace',"180","yes")
        # John W DONE
        #pinpay.chargeFee('5073368378245120','WorkspaceRental','Rental for June','Workspace',"120","yes")
        ## Bill Foss DONE
        #pinpay.chargeFee('4358001','WorkspaceRental','Rental for June','Workspace',"300","yes")
        # Adam Bastien DONE
        #pinpay.chargeFee('5668001','WorkspaceRental','Rental for June','Workspace',"120","yes")
        # Ian Cook 4 Weeks auto plot rental
        #pinpay.chargeFee('190001','AutoPlot','2 Weeks plot rental','Auto',"100","yes")
        #Craig Johnston for Battleship rental /1/2 space
        #pinpay.chargeFee('5689127638925312','WorkspaceRental','Rental for June','Workspace','37.50','yes')
        #
        updatePaymentData()
        res = membership.syncWithSubscriptions_with_retry(True)
        if res != 0:
            logger.error("cli_updatepayments sync failed with status code %d" % res)
        #db.session.commit()


        print ("PAYMENT DATA FINISHED")
