#import "ObjCExceptionCatch.h"

BOOL FreefallTryObjC(void (NS_NOESCAPE ^block)(void), NSError * _Nullable * _Nullable error) {
    @try {
        block();
        return YES;
    } @catch (NSException *exception) {
        if (error != NULL) {
            NSMutableDictionary *userInfo = [NSMutableDictionary dictionary];
            if (exception.reason != nil) {
                userInfo[NSLocalizedDescriptionKey] = exception.reason;
            } else if (exception.name != nil) {
                userInfo[NSLocalizedDescriptionKey] = exception.name;
            }
            if (exception.name != nil) {
                userInfo[@"NSExceptionName"] = exception.name;
            }
            *error = [NSError errorWithDomain:@"com.starixs.StarDive.ObjCException"
                                         code:1
                                     userInfo:userInfo];
        }
        return NO;
    }
}

@interface FreefallHALListenerToken ()
@property (nonatomic, copy, readonly) AudioObjectPropertyListenerBlock block;
@end

@implementation FreefallHALListenerToken

- (instancetype)initWithBlock:(AudioObjectPropertyListenerBlock)block {
    self = [super init];
    if (self != nil) {
        _block = [block copy];
    }
    return self;
}

@end

FreefallHALListenerToken * _Nullable FreefallHALAddPropertyListenerBlock(
    AudioObjectID objectID,
    const AudioObjectPropertyAddress *address,
    dispatch_queue_t _Nullable queue,
    AudioObjectPropertyListenerBlock listener,
    OSStatus *outStatus
) {
    FreefallHALListenerToken *token = [[FreefallHALListenerToken alloc] initWithBlock:listener];
    OSStatus status = AudioObjectAddPropertyListenerBlock(objectID, address, queue, token.block);
    if (outStatus != NULL) {
        *outStatus = status;
    }
    return status == noErr ? token : nil;
}

OSStatus FreefallHALRemovePropertyListenerBlock(
    AudioObjectID objectID,
    const AudioObjectPropertyAddress *address,
    dispatch_queue_t _Nullable queue,
    FreefallHALListenerToken *token
) {
    if (token == nil || token.block == nil) {
        return kAudioHardwareBadObjectError;
    }
    return AudioObjectRemovePropertyListenerBlock(objectID, address, queue, token.block);
}
