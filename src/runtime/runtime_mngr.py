"""
   Runtime manager keeps a list of modules and handles pubsub messages (create/delete modules) according 
   to config topic dict keys
   Once it receives pubsub connection notification, it starts tryting to register the runtime
   
   NOTE/TODO: We will register again everytime we lose mqtt connection (we are retrying to connect)
"""
from logzero import logger
import uuid
import threading
import time
import atexit
from typing import Dict

from common import settings, InvalidArgument
from model import Result, RuntimeTopics
from model import Runtime, Module, MessageType, Action
from pubsub import PubsubHandler
from launcher import LauncherContext
from pubsub import PubsubListner, PubsubMessage
from common.exception import MissingField, RuntimeException, LauncherException

class RuntimeMngr(PubsubHandler):
    """Runtime Manager; handles topic messages"""

    def __init__(self, **kwargs):
        self.__modules: Dict[str, MngrModule] = {} # dictionary of MngrModules by module uuid
        self.__modules_lock = threading.Lock()
        self.__lastwill_msg = None
        self.__conn_event = threading.Event()
        self.__reg_event = threading.Event()
        self.__init_done_event = threading.Event()
        self.__ka_exit = threading.Event()
        self.__pending_delete_msgs: Dict[str, PubsubMessage] = {} # dictionary messages waiting module exit notification
        self.__exited = False


        self.__rt = Runtime(topics=kwargs.get('topics', settings.get('topics')), **kwargs.get('runtime', settings.get('runtime')))

        # register exit handler to send delete runtime request
        atexit.register(self.__exit_handler)

    def __exit_handler(self):
        """ Exit handler; do some cleanup """
        if self.__exited: return
                
        # try to gracefully stop threads
        self.__reg_event.set() # in case we are still trying to register
        self.__ka_exit.set()
        
        # stop containers
        with self.__modules_lock:
            for (_, mod) in self.__modules.items():
                mod.stop()
        
        # publish last will before exit
        if self.__lastwill_msg is not None:
            self.__pubsub_client.message_publish(self.__lastwill_msg)
            
        time.sleep(1) # need time to publish
        
        self.__exited = True

    def exit(self):
        self.__exit_handler()
        self.__pubsub_client.disconnect()

    def pubsub_connected(self, client):
        """ Once we are connected on pubsub, try to to register 
            NOTE/TODO: We will register again everytime we lose mqtt connection (we are retrying to connect)
        """
        self.__conn_event.set() # signal event
        self.__pubsub_client = client
        
        # set last will; sent if we dont disconnect properly
        self.__lastwill_msg = self.__rt.delete_runtime_msg()
        self.__pubsub_client.last_will_set(self.__lastwill_msg)

        # subscribe to runtimes to receive registration confirmation
        self.__pubsub_client.message_handler_add(self.__rt.topics.runtimes, self.reg)

        reg_attempts = self.__rt.reg_attempts
        if reg_attempts < 0:
            # skip registration
            self.__register_runtime_done()
        else:
            # start a thread to send registration messages once we are connected
            self.__reg_thread = threading.Thread(target=self.__register_runtime_send,
                args=(
                    self.__rt.create_runtime_msg(),
                    self.__rt.reg_timeout_seconds,
                    self.__rt.reg_attempts,
                    self.__rt.reg_fail_error))
            self.__reg_thread.start()

    def pubsub_error(self, desc, data):
        logger.error("%s: %s", desc, data)

    def wait_init(self, timeout_secs=15):
        evt_flag = self.__init_done_event.wait(timeout_secs)
        if not evt_flag:
            raise RuntimeException("timeout waiting for init.", f"Runtime init failed after {timeout_secs} secs")

    def __wait_reg(self, timeout_secs=10):
        evt_flag = self.__conn_event.wait(timeout_secs)
        if not evt_flag:
            raise RuntimeException("timeout waiting for MQTT connection.", "Could not connect.") 
                 
        evt_flag = self.__reg_event.wait(timeout_secs)
        return evt_flag

    def __inactivity_monitor(self, check_interval_sec, timeout_sec):
        """Inactivity monitor thread; checks each module for activity and deletes idle ones."""
        logger.info(f"Starting inactivity monitor (timeout={timeout_sec}s, check_interval={check_interval_sec}s).")

        while True:
            exit_flag = self.__ka_exit.wait(check_interval_sec)
            if exit_flag:
                break

            now = time.time()
            to_delete = []

            with self.__modules_lock:
                snapshot = list(self.__modules.items())

            for mod_uuid, mngr_mod in snapshot:
                try:
                    active = mngr_mod.module_launcher.is_active()
                    with self.__modules_lock:
                        if mod_uuid not in self.__modules:
                            continue
                        if active:
                            mngr_mod.last_active_at = now
                        elif now - mngr_mod.last_active_at > timeout_sec:
                            logger.info(f"Module {mod_uuid} inactive for >{timeout_sec}s; scheduling deletion.")
                            to_delete.append(mod_uuid)
                except Exception as err:
                    logger.error(f"InactivityMonitor ({mod_uuid}): {err}")

            for mod_uuid in to_delete:
                try:
                    self.__delete_inactive_module(mod_uuid)
                except Exception as err:
                    logger.error(f"InactivityMonitor delete ({mod_uuid}): {err}")

    def __delete_inactive_module(self, mod_uuid):
        """Stop a module that has been idle too long. The exit callback publishes the delete message."""
        with self.__modules_lock:
            mngr_mod = self.__modules.get(mod_uuid)
        if not mngr_mod:
            return

        logger.info(f"Deleting inactive module {mod_uuid}.")
        try:
            mngr_mod.stop()
        except LauncherException:
            self.__module_exit(mod_uuid)

    def __module_keepalive(self, mngr_mod):
        """Return the keepalive data of a module; None if its stats are not available, so that one
           module cannot stop the keepalive of the runtime and the other modules"""
        try:
            return mngr_mod.module.keepalive_attrs(mngr_mod.module_launcher.get_stats())
        except Exception as err:
            logger.error(f"KeepAlive ({mngr_mod.module.uuid}): {err}")
            return None

    def __keepalive(self, ka_interval_secs):
        """Keepalive thread; sends keepalive messages periodically """
        logger.info("Starting keepalive.")
        
        while True:
            exit_flag = self.__ka_exit.wait(ka_interval_secs)
            if exit_flag: break # event is set; exit
            
            try:
                with self.__modules_lock:
                    mngr_mods = list(self.__modules.values())
                children = [self.__module_keepalive(m) for m in mngr_mods]
                keepalive_msg = self.__rt.keepalive_msg(children)
                logger.debug("Sending keepalive.")
                self.__pubsub_client.message_publish(keepalive_msg) 
            except Exception as err: # catch all so thread does not stop
                logger.error(f"KeepAlive: {err}")
            
    def __register_runtime_send(self, reg_msg, timeout_secs, reg_attempts, reg_fail_error):
        """Register thread; sends register messages every timeout interval
           until register event is set"""

        reg_count = reg_attempts
        if reg_attempts == 0: reg_count = -1    
        reg_flag = False
        while True:
            logger.info(f"Runtime attempting to register... {reg_count}");
            self.__pubsub_client.message_publish(reg_msg)
            reg_flag = self.__wait_reg(timeout_secs)
            if reg_flag: break # event is set; registration response received
            if reg_count > 0: reg_count = reg_count - 1
            if reg_count == 0: break

        if not reg_flag:
            if reg_fail_error: raise RuntimeException("runtime registration failed.", "Could not register runtime after {} attempts.".format(reg_attempts))
            else: 
                logger.info("No registration response after {} attempts.".format(reg_attempts))
                self.__reg_event.set()
         
        self.__register_runtime_done()
         
    def __register_runtime_done(self):
        """Finish registration; subscribes to topics and starts keepalive"""
        
        # remove subscription to reg topic
        self.__pubsub_client.message_handler_remove(self.__rt.topics.runtimes)

        # subscribe to runtime control topic to receive module requests
        self.__pubsub_client.message_handler_add(self.__rt.topics.modules, self.control)
                            
        # start keepalive
        ka_interval_sec = self.__rt.ka_interval_sec
        if ka_interval_sec:
            self.__ka_thread = threading.Thread(target=self.__keepalive,
                args=(ka_interval_sec,))
            self.__ka_thread.start()

        # start inactivity monitor
        inactivity_timeout_sec = self.__rt.inactivity_timeout_sec
        inactivity_check_interval_sec = self.__rt.inactivity_check_interval_sec
        if inactivity_timeout_sec:
            self.__inactivity_thread = threading.Thread(
                target=self.__inactivity_monitor,
                args=(inactivity_check_interval_sec, inactivity_timeout_sec))
            self.__inactivity_thread.start()

        # flag init is done
        logger.info("Runtime registration done (or skiped).")
        self.__init_done_event.set()
                
    def reg(self, decoded_msg):
        msg_data = decoded_msg.get('data')
        if msg_data.get('result') == Result.ok:
            self.__reg_event.set()

    def control(self, msg):
        """Handle control messages."""

        # ignore messages from ourselfs
        msg_from = None
        try: 
            msg_from = msg.payload['from']
            if msg_from == self.__rt.uuid:
                return None
        except KeyError:
            pass

        logger.debug("\n[Control] {}".format(msg.payload))

        msg_type = msg.get('type')

        if msg_type == MessageType.request:
            action = msg.get('action')
            if action == Action.create:
                return self.__create_module(msg)
            elif action == Action.delete:
                return self.__delete_module(msg)
            else:
                raise InvalidArgument('action', action, msg)
        else:
            raise InvalidArgument('type', msg_type, msg)

    def module_exists(self, mod_uuid):
        with self.__modules_lock:
            return mod_uuid in self.__modules

    def __module_exit(self, mod_uuid):
        logger.debug(f"module {mod_uuid} exited")
        
        module = None
        # remove module from our module list
        with self.__modules_lock:    
            try:
                module = self.__modules.pop(mod_uuid).module
            except KeyError as ke:
                raise RuntimeException("Error deleting", "Module {} is not known".format(mod_uuid)) from ke

        # check if this is due to a delete request
        delete_msg = None
        try:
            delete_msg = self.__pending_delete_msgs.pop(mod_uuid)
        except KeyError:
            delete_msg = module.delete_msg()

        self.__pubsub_client.message_publish(delete_msg)
        
    def __create_module(self, create_msg: PubsubMessage):
        """Handle create message."""

        mod = create_msg.get('data')

        # only care about messages with us as parent
        try:
            if mod['parent'] != self.__rt.uuid and mod['parent'] != self.__rt.name:
                raise InvalidArgument("parent", "Parent does not match this runtime")
        except KeyError:
            raise InvalidArgument("parent", "Parent is required")

        mod['parent'] = self.__rt.uuid # make sure we use uuid from now on
        mod_uuid = mod.get('uuid')
        if mod_uuid: 
            with self.__modules_lock:
                if self.__modules.get(mod_uuid):
                    raise InvalidArgument("uuid", "Module {} already exists".format(mod_uuid))
        else: 
            raise InvalidArgument("uuid", "Module UUID is required")

        logger.info(f"Starting module {mod_uuid}.")

        module = Module(self.__rt.topics.mio, **mod)

        mngr_module = MngrModule(module, self.__pubsub_client)
        with self.__modules_lock:
            self.__modules[module.uuid] = mngr_module

        mngr_module.start(lambda: self.__module_exit(module.uuid))

        # confirm create request
        return module.confirm_msg(create_msg)

    def __delete_module(self, delete_msg):
        """Handle delete message."""

        mod_uuid = delete_msg.get('data').get('uuid')
        if not mod_uuid: 
            raise MissingField("UUID field missing (trying to delete)")
        
        logger.info(f"Stopping module {mod_uuid}.")
        
        with self.__modules_lock:
            try:
                mod_mngr = self.__modules[mod_uuid]
            except KeyError as ke:
                raise InvalidArgument("uuid", "Module {} does not exist (trying to delete)".format(mod_uuid)) from ke

        # NOTE: a delete module will be sent by module exit handler
        try:
            mod_mngr.stop()
        except LauncherException:
            logger.warning("Module not running.")

            self.__module_exit(mod_mngr.module.uuid)

        # save pending delete message to be sent later;
        # will be sent when a module exit notification is received
        # TODO: add some timeout mechanism
        self.__pending_delete_msgs[mod_uuid] = mod_mngr.module.confirm_msg(delete_msg)
        
class MngrModule():
    """Keep a module instance and a module laucher for each module started"""        
    
    def __init__(self, module: Module, pubsubc: PubsubListner):
        """
            Arguments
            ---------
                module:
                    module object
                pubsubc:
                    a pubsub client object the module streamer uses to publish messages
        """
        self.module = module
        self.last_active_at = time.time()

        # setup launcher, force container name to match module name
        self.module_launcher = LauncherContext.get_launcher_for_module(module, pubsubc=pubsubc)

    def start(self, on_module_exit_call):
        return self.module_launcher.start_module(on_module_exit_call)
    
    def stop(self):
        self.module_launcher.stop_module()

